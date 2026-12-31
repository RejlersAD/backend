"""
HR Core Service Layer - Employee Master Service

This service abstracts all employee data operations and provides:
1. Unified employee lookups (handles all legacy identifiers)
2. Photo upload/management (single source)
3. Employee lifecycle operations
4. Backward compatibility bridge

CRITICAL: All employee operations should go through this service layer
to ensure data consistency across legacy and new tables.
"""
import logging
import uuid
import calendar
import random
from typing import Optional, Dict, Any, List
from django.db import transaction, models
from django.utils import timezone
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.files.storage import default_storage
from PIL import Image, UnidentifiedImageError

from apps.hr_core.models import EmployeeMaster

logger = logging.getLogger(__name__)

User = get_user_model()


def calculate_probation_end_date(join_date, months=6):
    """Add calendar months while safely handling month-end joining dates."""
    target_month = join_date.month + months
    target_year = join_date.year + (target_month - 1) // 12
    target_month = (target_month - 1) % 12 + 1
    target_day = min(join_date.day, calendar.monthrange(target_year, target_month)[1])
    return join_date.replace(year=target_year, month=target_month, day=target_day)


def probation_dates(join_date, start=None, end=None):
    from datetime import date
    from django.core.exceptions import ValidationError
    try:
        start = date.fromisoformat(start) if isinstance(start, str) and start else start or join_date
        end = date.fromisoformat(end) if isinstance(end, str) and end else end or calculate_probation_end_date(start)
    except (ValueError, TypeError, AttributeError):
        raise ValidationError('Enter valid probation start and end dates.')
    if end < start:
        raise ValidationError('Probation end date must be on or after its start date.')
    return start, end


class EmployeeService:
    """
    Centralized employee data access layer.
    
    Design Principle: Single Point of Entry
    - All employee CRUD operations go through this service
    - Handles dual-write during migration phase
    - Abstracts database structure from business logic
    """

    @staticmethod
    def _adopt_unlinked_stub(profile) -> Optional[EmployeeMaster]:
        """
        Reclaim an unlinked (user=NULL) EmployeeMaster stub for this profile.

        Historical imports and legacy table syncs create master rows that were
        never linked to an auth account. When such a stub matches the profile's
        employee ID and its email either matches or is blank, it is the same
        person's record — link it instead of creating a duplicate.
        """
        code = str(profile.employee_id or '').strip()
        if not code:
            return None
        stub = EmployeeMaster.objects.filter(
            models.Q(employee_number__iexact=code)
            | models.Q(employee_code__iexact=code)
            | models.Q(emp_code__iexact=code),
            user__isnull=True,
        ).filter(
            models.Q(email__iexact=profile.user.email)
            | models.Q(email__isnull=True)
            | models.Q(email='')
        ).first()
        if stub is None:
            return None
        stub.user = profile.user
        stub.save(update_fields=['user', 'updated_at'])
        logger.info(
            "[EmployeeService] Adopted unlinked EmployeeMaster %s (%s) for user %s",
            stub.pk, code, profile.user.email,
        )
        return stub

    @staticmethod
    def _point_profile_at(profile, employee):
        """Link a profile to its employee record, releasing an old account's claim on it.

        One employee can be linked to one profile only. When a login was moved to the
        record, the previous (often deleted) account still held the link, and every
        save for the new account failed on the unique constraint.
        """
        if profile.canonical_employee_id == employee.pk:
            return
        profiles = type(profile).objects
        if employee.user_id == profile.user_id:
            released = profiles.filter(canonical_employee=employee).exclude(pk=profile.pk).update(
                canonical_employee=None)
            if released:
                logger.warning(
                    '[EmployeeSync] employee %s released from a previous account and linked to profile %s',
                    employee.pk, profile.pk,
                )
        profiles.filter(pk=profile.pk).update(canonical_employee=employee)
        profile.canonical_employee = employee

    @staticmethod
    @transaction.atomic
    def sync_from_rbac_profile(profile, changed_fields=None) -> EmployeeMaster:
        """Mirror shared User/RBAC fields into the employee master record."""
        changed = set(changed_fields or ())
        sync_all = changed_fields is None
        user = profile.user
        # The login on the employee record decides who it belongs to. A profile can still
        # point at an old duplicate after a login is moved to the person's real record.
        employee = EmployeeMaster.objects.filter(user=user).first() or profile.canonical_employee
        if employee is None:
            employee = EmployeeService._adopt_unlinked_stub(profile)
        if employee is None:
            employee = EmployeeService.create_employee(
                user=user,
                email=user.email,
                first_name=user.first_name or '',
                last_name=user.last_name or '',
                department=profile.department or '',
                designation=profile.job_title or '',
            )
        EmployeeService._point_profile_at(profile, employee)

        updates = {}

        def requested(*names):
            return sync_all or bool(changed.intersection(names))

        if requested('first_name'):
            updates['first_name'] = user.first_name or ''
        if requested('last_name'):
            updates['last_name'] = user.last_name or ''
        if requested('email'):
            updates['email'] = user.email
        if requested('employee_id') and profile.employee_id:
            employee_code = str(profile.employee_id).strip()
            # employee_number / employee_code / emp_code are declared UNIQUE on
            # hr_employee_master. Another row (typically an unlinked legacy
            # import stub, which the serializer deliberately lets through) may
            # already hold the code. Writing it blindly either raises
            # IntegrityError after rbac_user_profiles was already saved, or —
            # where the DB constraint has drifted away — silently creates a
            # duplicate identifier. Only write each identifier when it is free.
            others = EmployeeMaster.objects.exclude(pk=employee.pk)
            identifier_targets = (
                ('employee_number', employee_code),
                ('employee_code', employee_code),
                ('emp_code', employee_code[:20]),
            )
            for column, code in identifier_targets:
                if not others.filter(**{f'{column}__iexact': code}).exists():
                    updates[column] = code
                else:
                    logger.warning(
                        '[EmployeeSync] %s=%r already held by another employee record; '
                        'kept existing value on employee %s',
                        column, code, employee.pk,
                    )
        if requested('department'):
            updates['department'] = profile.department or ''
        if requested('job_title'):
            title = profile.job_title or ''
            updates['designation'] = title
            updates['job_title_uae'] = title
        if requested('phone'):
            updates['phone_number'] = profile.phone or ''
        if requested('location'):
            updates['office'] = profile.location or ''
        if requested('manager_id', 'manager'):
            updates['manager'] = (
                EmployeeService.sync_from_rbac_profile(profile.manager, ())
                if profile.manager else None
            )
        if requested('status', 'is_active'):
            if not user.is_active or profile.status == 'inactive':
                updates['employment_status'] = 'suspended'
            elif employee.employment_status == 'suspended':
                updates['employment_status'] = 'active'

        if updates:
            for field, value in updates.items():
                setattr(employee, field, value)
            employee.save(update_fields=[*updates.keys(), 'updated_at'])
        return employee

    @staticmethod
    @transaction.atomic
    def sync_to_rbac_profile(employee: EmployeeMaster, changed_fields=None):
        """Mirror shared EmployeeMaster fields back to User/RBAC consumers."""
        from apps.rbac.models import UserProfile as RBACUserProfile

        changed = set(changed_fields or ())
        sync_all = changed_fields is None

        def requested(*names):
            return sync_all or bool(changed.intersection(names))

        user_updates = {}
        if requested('first_name'):
            user_updates['first_name'] = employee.first_name or ''
        if requested('last_name'):
            user_updates['last_name'] = employee.last_name or ''
        if requested('email'):
            user_updates['email'] = employee.email
        if user_updates:
            User.objects.filter(pk=employee.user_id).update(**user_updates)

        profile = RBACUserProfile.objects.filter(
            user_id=employee.user_id, is_deleted=False
        ).first()
        if profile is None:
            return None

        EmployeeService._point_profile_at(profile, employee)
        profile_updates = {}
        if requested('department'):
            profile_updates['department'] = employee.department or ''
        if requested('designation', 'job_title_uae', 'job_title_finland'):
            profile_updates['job_title'] = (
                employee.designation
                or employee.job_title_uae
                or employee.job_title_finland
                or ''
            )
        if requested('phone_number'):
            profile_updates['phone'] = employee.phone_number or ''
        if requested('office'):
            profile_updates['location'] = employee.office or ''
        if requested('employee_number', 'employee_code', 'emp_code'):
            profile_updates['employee_id'] = (
                employee.employee_number or employee.employee_code or employee.emp_code or ''
            )
        if requested('manager'):
            profile_updates['manager'] = (
                RBACUserProfile.objects.filter(
                    user_id=employee.manager.user_id, is_deleted=False
                ).first()
                if employee.manager else None
            )
        if profile_updates:
            RBACUserProfile.objects.filter(pk=profile.pk).update(**profile_updates)
            for field, value in profile_updates.items():
                setattr(profile, field, value)
        return profile
    
    # ========================================
    # LOOKUP METHODS (Unified Employee Retrieval)
    # ========================================
    
    @staticmethod
    def get_employee_by_any_identifier(identifier: str) -> Optional[EmployeeMaster]:
        """
        Get employee by ANY legacy identifier.
        
        Searches across:
        - employee_number (from user_profiles)
        - employee_code (from finance tables)
        - emp_code (from timesheet)
        - email
        
        Args:
            identifier: Any employee identifier string
            
        Returns:
            EmployeeMaster instance or None
        """
        try:
            return EmployeeMaster.objects.get(
                models.Q(employee_number=identifier) |
                models.Q(employee_code=identifier) |
                models.Q(emp_code=identifier) |
                models.Q(email=identifier)
            )
        except EmployeeMaster.DoesNotExist:
            logger.warning(f"Employee not found with identifier: {identifier}")
            return None
        except EmployeeMaster.MultipleObjectsReturned:
            logger.error(f"Multiple employees found with identifier: {identifier}")
            # Return first match, but log for investigation
            return EmployeeMaster.objects.filter(
                models.Q(employee_number=identifier) |
                models.Q(employee_code=identifier) |
                models.Q(emp_code=identifier) |
                models.Q(email=identifier)
            ).first()
    
    @staticmethod
    def get_employee_by_email(email: str) -> Optional[EmployeeMaster]:
        """Get employee by email address."""
        try:
            return EmployeeMaster.objects.get(email=email)
        except EmployeeMaster.DoesNotExist:
            return None
    
    @staticmethod
    def get_employee_by_user(user: User) -> Optional[EmployeeMaster]:
        """Get employee by Django User instance."""
        try:
            return EmployeeMaster.objects.get(user=user)
        except EmployeeMaster.DoesNotExist:
            return None
    
    @staticmethod
    def get_active_employees(department: str = None, branch: str = None) -> List[EmployeeMaster]:
        """
        Get all active employees with optional filters.
        
        Args:
            department: Filter by department
            branch: Filter by branch (RAD/RIN)
            
        Returns:
            QuerySet of active EmployeeMaster instances
        """
        queryset = EmployeeMaster.objects.filter(employment_status='active')
        
        if department:
            queryset = queryset.filter(department=department)
        
        if branch:
            queryset = queryset.filter(branch=branch)
        
        return queryset.select_related('user', 'manager')
    
    # ========================================
    # EMPLOYEE CREATION
    # ========================================
    
    @staticmethod
    def generate_employee_number(year: int = None) -> str:
        """
        Generate unique employee number.
        
        Format: EMP{YEAR}{4-digit-random}
        Example: EMP202612345
        
        Args:
            year: Year for employee number (defaults to current year)
            
        Returns:
            Unique employee number string
        """
        year = year or timezone.now().year
        
        # Try up to 10 times to generate unique number
        for _ in range(10):
            emp_num = f"EMP{year}{random.randint(1000, 9999)}"
            
            if not EmployeeMaster.objects.filter(employee_number=emp_num).exists():
                return emp_num
        
        # Fallback to UUID-based number if random fails
        unique_suffix = str(uuid.uuid4())[:8].upper()
        return f"EMP{year}{unique_suffix}"
    
    @staticmethod
    def generate_employee_code(first_name: str = '', last_name: str = '', branch: str = 'RAD') -> str:
        """
        Generate unique employee code for finance/payroll systems.
        
        Format: {BRANCH}-{INITIALS}-{YEAR}-{3-digit-sequence}
        Example: RAD-JD-2026-001, RIN-SA-2026-042
        
        Args:
            first_name: Employee first name
            last_name: Employee last name
            branch: Branch code (RAD/RIN)
            
        Returns:
            Unique employee code string
        """
        year = timezone.now().year
        
        # Generate initials
        first_initial = first_name[:1].upper() if first_name else 'X'
        last_initial = last_name[:1].upper() if last_name else 'X'
        initials = f"{first_initial}{last_initial}"
        
        # Try up to 50 times to generate unique code
        for sequence in range(1, 51):
            emp_code = f"{branch}-{initials}-{year}-{sequence:03d}"
            
            if not EmployeeMaster.objects.filter(employee_code=emp_code).exists():
                return emp_code
        
        # Fallback to random suffix if sequence fails
        random_suffix = random.randint(100, 999)
        return f"{branch}-{initials}-{year}-{random_suffix}"
    
    @staticmethod
    @transaction.atomic
    def create_employee(
        user: User,
        email: str = None,
        first_name: str = '',
        last_name: str = '',
        employee_number: str = None,
        employee_code: str = None,
        join_date = None,
        department: str = '',
        designation: str = '',
        branch: str = 'RAD',
        manager: EmployeeMaster = None,
        **additional_fields
    ) -> EmployeeMaster:
        """
        Create new employee master record.
        
        Automatically:
        - Generates employee_number if not provided
        - Generates employee_code if not provided (smart format based on name and branch)
        - Generates emp_code (truncated for biometric system)
        - Links to User instance
        - Creates initial leave balances (if leave management enabled)
        - Syncs data to legacy tables (during migration phase)
        
        Args:
            user: Django User instance
            email: Employee email (defaults to user.email)
            first_name: Employee first name (defaults to user.first_name)
            last_name: Employee last name (defaults to user.last_name)
            employee_number: Employee number (auto-generated if not provided)
            employee_code: Employee code for finance/payroll (auto-generated if not provided)
            join_date: Date of joining (defaults to today)
            department: Department name
            designation: Job designation
            branch: Branch (RAD/RIN)
            manager: Reporting manager (EmployeeMaster instance)
            **additional_fields: Any other EmployeeMaster fields
            
        Returns:
            Created EmployeeMaster instance
        """
        # Use provided values or fall back to user data
        email = email or user.email
        first_name = first_name or user.first_name or ''
        last_name = last_name or user.last_name or ''
        join_date = join_date or timezone.now().date()
        additional_fields['probation_start_date'], additional_fields['probation_end_date'] = probation_dates(
            join_date, additional_fields.get('probation_start_date'), additional_fields.get('probation_end_date'))
        
        # Generate unique identifiers if not provided
        if not employee_number:
            employee_number = EmployeeService.generate_employee_number()
        
        if not employee_code:
            employee_code = EmployeeService.generate_employee_code(
                first_name=first_name,
                last_name=last_name,
                branch=branch
            )
        
        # Generate emp_code (truncated for biometric system - 20 char limit)
        emp_code = employee_code[:20] if len(employee_code) <= 20 else employee_number[:10]
        
        # Create employee master record
        employee = EmployeeMaster.objects.create(
            user=user,
            email=email,
            first_name=first_name,
            last_name=last_name,
            employee_number=employee_number,
            employee_code=employee_code,
            emp_code=emp_code,
            join_date=join_date,
            department=department,
            designation=designation,
            branch=branch,
            manager=manager,
            employment_status='probation',  # Default to probation for new joiners
            **additional_fields
        )
        
        logger.info(f"Created employee: {employee.employee_number} | Code: {employee.employee_code} | Email: {employee.email}")
        
        return employee
        
        logger.info(f"Created employee master record: {employee.employee_number} ({employee.email})")
        
        # Initialize leave balances (if leave management app is enabled)
        try:
            from apps.payroll.models import LeaveType
            from apps.hr_core.models import EmployeeLeaveBalance  # Will create this model next
            
            current_year = timezone.now().year
            
            for leave_type in LeaveType.objects.filter(is_active=True):
                EmployeeLeaveBalance.objects.create(
                    employee=employee,
                    leave_type=leave_type,
                    current_balance=leave_type.initial_balance or 0,
                    year=current_year
                )
            
            logger.info(f"Initialized leave balances for {employee.employee_number}")
        except ImportError:
            logger.debug("Leave management not enabled, skipping leave balance initialization")
        
        # TODO: Dual-write to legacy tables during migration phase
        # This will be enabled in Phase 2 of migration
        # EmployeeService._sync_to_legacy_tables(employee)
        
        return employee
    
    # ========================================
    # PHOTO MANAGEMENT (Unified configured storage)
    # ========================================
    
    @staticmethod
    def upload_employee_photo(
        employee: EmployeeMaster,
        photo_file,
        uploaded_by: User = None
    ) -> str:
        """
        Upload an employee photo to the configured storage and update the record.
        
        This is the SINGLE photo upload method for the entire platform.
        Replaces:
        - User avatar upload
        - Onboarding photo upload
        - Profile photo upload
        
        Args:
            employee: EmployeeMaster instance
            photo_file: File object (InMemoryUploadedFile or TemporaryUploadedFile)
            uploaded_by: User who uploaded the photo (for audit)
            
        Returns:
            Accessible photo URL
            
        Raises:
            ValueError: If file validation fails
        """
        # Validate both the declared MIME type and the actual decoded image.
        # The extension is derived from the decoded format, never from the
        # user-supplied filename.
        allowed_types = {'image/jpeg', 'image/jpg', 'image/png', 'image/webp'}
        content_type = (
            photo_file.content_type.lower()
            if hasattr(photo_file, 'content_type') and photo_file.content_type
            else 'unknown'
        )

        if content_type not in allowed_types:
            raise ValueError('Invalid file type. Allowed: JPEG, PNG, WebP')
        
        # Validate file size (5MB max)
        max_size = 5 * 1024 * 1024  # 5MB in bytes
        if photo_file.size > max_size:
            raise ValueError(f"File too large: {photo_file.size} bytes. Maximum: {max_size} bytes (5MB)")
        
        try:
            image = Image.open(photo_file)
            image_format = str(image.format or '').upper()
            width, height = image.size
            image.verify()
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise ValueError('The selected file is not a valid image') from exc
        finally:
            photo_file.seek(0)

        allowed_formats = {'JPEG': 'jpg', 'PNG': 'png', 'WEBP': 'webp'}
        if image_format not in allowed_formats:
            raise ValueError('Invalid image format. Allowed: JPEG, PNG, WebP')
        if width > 4096 or height > 4096:
            raise ValueError('Image dimensions must not exceed 4096 x 4096 pixels')

        file_ext = allowed_formats[image_format]
        # Keep the key below the legacy User.avatar ImageField's 100-character
        # limit while retaining an employee-specific folder and unique name.
        filename = f"profile-{uuid.uuid4().hex[:12]}.{file_ext}"

        if getattr(settings, 'USE_S3', False):
            from apps.core.s3_service import S3Service

            s3_service = S3Service()
            upload_result = s3_service.upload_file(
                photo_file,
                folder_type='avatars',
                filename=filename,
                content_type=content_type,
                metadata={'employee_id': str(employee.id)},
            )
            if not upload_result.get('success'):
                raise RuntimeError(upload_result.get('error') or 'Photo storage upload failed')
            storage_key = upload_result['key']
            photo_url = s3_service.get_presigned_url(storage_key, expiration=604800)
        else:
            storage_key = default_storage.save(
                f"employee_photos/{employee.id}/{filename}",
                photo_file,
            )
            photo_url = default_storage.url(storage_key)

        if not photo_url:
            raise RuntimeError('Photo storage did not return an accessible URL')
        
        # Update employee record
        employee.photo_file_path = storage_key
        employee.photo_url = photo_url
        employee.photo_file_size = photo_file.size
        employee.photo_mime_type = content_type
        employee.photo_uploaded_at = timezone.now()
        
        if uploaded_by:
            employee.last_updated_by = uploaded_by
        
        employee.save(update_fields=[
            'photo_file_path',
            'photo_url',
            'photo_file_size',
            'photo_mime_type',
            'photo_uploaded_at',
            'last_updated_by',
            'updated_at'
        ])
        
        # Keep the legacy User avatar reference aligned without storing a URL
        # in an ImageField. The binary itself still has one storage location.
        # Historical/imported EmployeeMaster rows may intentionally have no
        # login account. The employee photo is still valid and is resolved via
        # UserProfile.canonical_employee, so legacy avatar synchronization must
        # not turn an otherwise successful upload into a 500 response.
        if employee.user_id:
            employee.user.avatar.name = storage_key
            employee.user.save(update_fields=['avatar'])
        
        logger.info(f"Photo uploaded successfully for {employee.employee_number}")
        
        return photo_url
    
    @staticmethod
    def get_employee_photo_url(employee: EmployeeMaster, refresh: bool = False) -> Optional[str]:
        """
        Get employee photo URL, optionally refreshing presigned URL.
        
        Args:
            employee: EmployeeMaster instance
            refresh: If True, regenerate presigned URL
            
        Returns:
            Presigned S3 URL or None
        """
        if not employee.photo_file_path:
            return None
        
        if refresh or not employee.photo_url:
            employee.refresh_photo_url()
        
        return employee.photo_url
    
    # ========================================
    # EMPLOYMENT STATUS UPDATES
    # ========================================
    
    @staticmethod
    @transaction.atomic
    def confirm_employee(
        employee: EmployeeMaster,
        confirmation_date=None,
        updated_by: User = None
    ) -> EmployeeMaster:
        """
        Confirm employee after probation.
        
        Args:
            employee: EmployeeMaster instance
            confirmation_date: Date of confirmation (defaults to today)
            updated_by: User who confirmed
            
        Returns:
            Updated EmployeeMaster instance
        """
        employee.employment_status = 'active'
        employee.confirmation_date = confirmation_date or timezone.now().date()
        
        if updated_by:
            employee.last_updated_by = updated_by
        
        employee.save(update_fields=['employment_status', 'confirmation_date', 'last_updated_by', 'updated_at'])
        
        logger.info(f"Employee confirmed: {employee.employee_number} on {employee.confirmation_date}")
        
        return employee
    
    @staticmethod
    @transaction.atomic
    def exit_employee(
        employee: EmployeeMaster,
        exit_date,
        updated_by: User = None
    ) -> EmployeeMaster:
        """
        Mark employee as exited.
        
        Args:
            employee: EmployeeMaster instance
            exit_date: Last working day
            updated_by: User who processed exit
            
        Returns:
            Updated EmployeeMaster instance
        """
        employee.employment_status = 'exited'
        employee.exit_date = exit_date
        
        if updated_by:
            employee.last_updated_by = updated_by
        
        employee.save(update_fields=['employment_status', 'exit_date', 'last_updated_by', 'updated_at'])
        
        logger.info(f"Employee exited: {employee.employee_number} on {exit_date}")
        
        return employee
    
    # ========================================
    # LEGACY TABLE SYNC (Migration Phase Only)
    # ========================================
    
    @staticmethod
    def _sync_to_legacy_tables(employee: EmployeeMaster):
        """
        Sync employee data to legacy tables during migration phase.
        
        This method will be enabled during Phase 2 (dual-write).
        Syncs to:
        - user_profiles
        - finance_employee_salary_info
        - onboarding_record
        
        NOTE: This is temporary and will be removed after full migration.
        """
        # TODO: Implement dual-write logic
        # Will be activated in Phase 2 of migration plan
        pass
    
    # ========================================
    # BULK OPERATIONS
    # ========================================
    
    @staticmethod
    def get_employees_by_department(department: str) -> List[EmployeeMaster]:
        """Get all employees in a department."""
        return EmployeeMaster.objects.filter(
            department=department,
            employment_status__in=['active', 'probation']
        ).select_related('user', 'manager')
    
    @staticmethod
    def get_direct_reports(manager: EmployeeMaster) -> List[EmployeeMaster]:
        """Get all direct reports of a manager."""
        return EmployeeMaster.objects.filter(
            manager=manager,
            employment_status__in=['active', 'probation']
        ).select_related('user')
    
    @staticmethod
    def search_employees(query: str, limit: int = 50) -> List[EmployeeMaster]:
        """
        Search employees by name, email, or employee number.
        
        Args:
            query: Search string
            limit: Maximum results to return
            
        Returns:
            List of matching EmployeeMaster instances
        """
        return EmployeeMaster.objects.filter(
            models.Q(first_name__icontains=query) |
            models.Q(last_name__icontains=query) |
            models.Q(email__icontains=query) |
            models.Q(employee_number__icontains=query) |
            models.Q(employee_code__icontains=query)
        ).select_related('user', 'manager')[:limit]
