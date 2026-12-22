"""
Payroll Intelligence — Serializers
"""
from rest_framework import serializers
from django.contrib.auth import get_user_model

from .models import (
    PayrollValidationLog,
    PayrollAuditAlert,
    ProjectCostAllocation,
    AIInsightSnapshot,
    ChatbotMessage,
    PublicHoliday,
    AttendanceOverride,
    SalaryComponent,
    EmployeeSalaryStructure,
    SalaryHistory,
)

User = get_user_model()


class PayrollValidationLogSerializer(serializers.ModelSerializer):
    employee_name = serializers.SerializerMethodField()
    resolved_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = PayrollValidationLog
        fields = [
            'id', 'payroll_run', 'employee_salary_info', 'employee_name',
            'rule_id', 'rule_label', 'severity', 'description',
            'suggested_action', 'is_resolved', 'resolved_by',
            'resolved_by_name', 'resolved_at', 'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def get_employee_name(self, obj):
        if obj.employee_salary_info:
            u = obj.employee_salary_info.user
            return f'{u.first_name} {u.last_name}'.strip() or u.email
        return None

    def get_resolved_by_name(self, obj):
        if obj.resolved_by:
            return f'{obj.resolved_by.first_name} {obj.resolved_by.last_name}'.strip() or obj.resolved_by.email
        return None


class PayrollAuditAlertSerializer(serializers.ModelSerializer):
    employee_name       = serializers.SerializerMethodField()
    alert_type_display  = serializers.CharField(source='get_alert_type_display', read_only=True)
    severity_display    = serializers.CharField(source='get_severity_display', read_only=True)
    status_display      = serializers.CharField(source='get_status_display', read_only=True)
    acknowledged_by_name = serializers.SerializerMethodField()

    class Meta:
        model  = PayrollAuditAlert
        fields = [
            'id', 'payroll_run', 'compared_to_run', 'employee_salary_info',
            'employee_name', 'alert_type', 'alert_type_display',
            'severity', 'severity_display', 'change_percent',
            'previous_value', 'current_value', 'root_cause',
            'suggested_action', 'status', 'status_display',
            'acknowledged_by', 'acknowledged_by_name', 'acknowledged_at',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def get_employee_name(self, obj):
        if obj.employee_salary_info:
            u = obj.employee_salary_info.user
            return f'{u.first_name} {u.last_name}'.strip() or u.email
        return None

    def get_acknowledged_by_name(self, obj):
        if obj.acknowledged_by:
            return f'{obj.acknowledged_by.first_name} {obj.acknowledged_by.last_name}'.strip()
        return None


class ProjectCostAllocationSerializer(serializers.ModelSerializer):
    class Meta:
        model  = ProjectCostAllocation
        fields = [
            'id', 'salary_slip', 'project_code', 'project_name',
            'cost_center', 'allocated_hours', 'allocation_percent',
            'allocated_cost', 'currency', 'month', 'year',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at']


class AIInsightSnapshotSerializer(serializers.ModelSerializer):
    insight_type_display = serializers.CharField(source='get_insight_type_display', read_only=True)
    severity_display     = serializers.CharField(source='get_severity_display', read_only=True)
    employee_name        = serializers.SerializerMethodField()

    class Meta:
        model  = AIInsightSnapshot
        fields = [
            'id', 'employee_salary_info', 'employee_name',
            'insight_type', 'insight_type_display',
            'severity', 'severity_display',
            'title', 'description', 'value', 'metadata',
            'month', 'year', 'computed_at', 'expires_at',
        ]
        read_only_fields = ['id', 'computed_at']

    def get_employee_name(self, obj):
        u = obj.employee_salary_info.user
        return f'{u.first_name} {u.last_name}'.strip() or u.email


class ChatbotMessageSerializer(serializers.ModelSerializer):
    class Meta:
        model  = ChatbotMessage
        fields = [
            'id', 'user', 'session_id', 'role', 'content',
            'intent', 'data_payload', 'persona', 'created_at',
        ]
        read_only_fields = ['id', 'user', 'created_at']


# ──────────────────────────────────────────────────────────────────────────────
# Leave Record serializers
# ──────────────────────────────────────────────────────────────────────────────
from .models import EmployeeLeaveRecord, EmployeeLeaveMonthly  # noqa: E402


class EmployeeLeaveMonthlySerializer(serializers.ModelSerializer):
    month_label = serializers.CharField(source='get_month_display', read_only=True)

    class Meta:
        model  = EmployeeLeaveMonthly
        fields = ['id', 'month', 'month_label', 'earned', 'taken', 'encashed', 'balance']
        read_only_fields = ['id']


class EmployeeLeaveRecordSerializer(serializers.ModelSerializer):
    monthly_breakdown = EmployeeLeaveMonthlySerializer(many=True, read_only=True)
    branch_display    = serializers.CharField(source='get_branch_display', read_only=True)
    # EmployeeLeaveRecord has no leave_type FK — it's a single annual-entitlement
    # aggregate imported from the HR Excel (see import_leave_excel.py /
    # leave_accrual.py), not a per-leave-type breakdown. Every row here is the
    # UAE-mandated Annual Leave entitlement, so surface that as a constant
    # label rather than leaving the frontend's "Leave Type" column blank.
    leave_type_name   = serializers.SerializerMethodField()

    class Meta:
        model  = EmployeeLeaveRecord
        fields = [
            'id', 'employee_code', 'employee_name', 'department',
            'job_title', 'joining_date', 'annual_entitlement', 'year',
            'branch', 'branch_display', 'leave_type_name',
            'total_earned', 'total_taken', 'total_encashed', 'leave_balance',
            'carryforward', 'source_file', 'imported_at', 'monthly_breakdown',
        ]
        # Only carryforward is editable via PATCH (HR/Admin — see
        # EmployeeLeaveRecordViewSet.perform_update); every other field is
        # HR-Excel-imported data and stays read-only through this serializer.
        read_only_fields = [
            'id', 'employee_code', 'employee_name', 'department',
            'job_title', 'joining_date', 'annual_entitlement', 'year',
            'branch', 'total_earned', 'total_taken', 'total_encashed',
            'leave_balance', 'source_file', 'imported_at',
        ]

    def get_leave_type_name(self, obj):
        return 'Annual Leave'

    def validate_carryforward(self, value):
        from .services.leave_accrual import MAX_CARRYFORWARD_DAYS, carryforward_exceeds_limit
        if self.instance and carryforward_exceeds_limit(value, self.instance.year):
            raise serializers.ValidationError(
                f'Carry forward into {self.instance.year} cannot exceed {MAX_CARRYFORWARD_DAYS} days.')
        return value

    def to_representation(self, obj):
        """Show approved leave in its month, so the months add up to the totals."""
        from decimal import Decimal
        from .services.leave_accrual import compute_running_balance
        from .services.leave_sync import posted_leave_by_month
        data = super().to_representation(obj)
        posted = posted_leave_by_month([obj]).get(obj.pk)
        if not posted:
            return data
        rows = [{'month': row.month, 'earned': row.earned, 'encashed': row.encashed,
                 'taken': row.taken + posted.get(row.month, Decimal('0'))} for row in obj.monthly_breakdown.all()]
        taken = {row['month']: row['taken'] for row in rows}
        balances = compute_running_balance(obj.carryforward, rows)
        for row in data['monthly_breakdown']:
            row['taken'] = f"{taken[row['month']]:.4f}"
            row['balance'] = f"{balances[row['month']]:.4f}"
        return data


class EmployeeLeaveRecordListSerializer(serializers.ModelSerializer):
    """Lightweight serializer for list view (no monthly breakdown)."""
    branch_display  = serializers.CharField(source='get_branch_display', read_only=True)
    # See EmployeeLeaveRecordSerializer above — no leave_type FK on this model.
    leave_type_name = serializers.SerializerMethodField()
    # January..December annual leave taken: workbook history plus approvals.
    taken_by_month  = serializers.SerializerMethodField()

    class Meta:
        model  = EmployeeLeaveRecord
        fields = [
            'id', 'employee_code', 'employee_name', 'department',
            'job_title', 'joining_date', 'annual_entitlement', 'year',
            'branch', 'branch_display', 'leave_type_name',
            'total_earned', 'total_taken', 'total_encashed', 'leave_balance',
            'carryforward', 'imported_at', 'taken_by_month',
        ]
        read_only_fields = ['id', 'imported_at']

    def get_leave_type_name(self, obj):
        return 'Annual Leave'

    def get_taken_by_month(self, obj):
        posted = self.context.get('posted_leave', {}).get(obj.pk, {})
        stored = {row.month: row.taken for row in obj.monthly_breakdown.all()}
        return [float(stored.get(month, 0) + posted.get(month, 0)) for month in range(1, 13)]


# ────────────────────────────────────────────────────────────────────────────────
# Leave Type + Leave Request serializers
# ────────────────────────────────────────────────────────────────────────────────
from .models import LeaveType, LeaveRequest  # noqa: E402


class LeaveTypeSerializer(serializers.ModelSerializer):
    class Meta:
        model  = LeaveType
        fields = [
            'id', 'code', 'name', 'color_hex',
            'badge_bg', 'badge_text', 'badge_border',
            'category',
            'is_paid', 'requires_approval', 'requires_document',
            'is_active', 'display_order',
        ]
        read_only_fields = ['id']


class LeaveRequestSerializer(serializers.ModelSerializer):
    leave_type_detail    = LeaveTypeSerializer(source='leave_type', read_only=True)
    status_display       = serializers.SerializerMethodField()
    reviewed_by_name     = serializers.SerializerMethodField()
    rm_reviewed_by_name  = serializers.SerializerMethodField()
    substitute_employee_name = serializers.SerializerMethodField()
    can_review = serializers.SerializerMethodField()
    employee_photo_url = serializers.SerializerMethodField()
    employee_profile_id = serializers.SerializerMethodField()
    line_manager_name = serializers.SerializerMethodField()
    review_stage = serializers.SerializerMethodField()
    workflow_status = serializers.SerializerMethodField()
    workflow_stage = serializers.SerializerMethodField()
    approval_steps = serializers.SerializerMethodField()
    can_refer = serializers.SerializerMethodField()
    referral_history = serializers.SerializerMethodField()
    department_head_notification_status = serializers.SerializerMethodField()

    class Meta:
        model  = LeaveRequest
        fields = [
            'id', 'employee', 'canonical_employee', 'employee_code', 'employee_name', 'department',
            'selected_manager',
            'leave_type', 'leave_type_detail',
            'start_date', 'end_date', 'half_day', 'days_requested', 'reason',
            'requested_start_date', 'requested_end_date', 'requested_days', 'hr_balance_override', 'hr_override_reason',
            # SOFT-CODED: Additional fields for enhanced leave tracking
            'contact_number', 'substitute_employee', 'substitute_employee_name', 
            'substitute_name', 'attachment',
            'status', 'status_display',
            'reviewed_by', 'reviewed_by_name', 'reviewed_at', 'reviewer_note',
            # Stage-1 Reporting Manager fields
            'rm_reviewed_by', 'rm_reviewed_by_name', 'rm_reviewed_at', 'rm_note',
            'workflow_instance', 'workflow_status', 'workflow_stage', 'can_review', 'line_manager_name', 'review_stage', 'employee_photo_url', 'employee_profile_id',
            'created_at', 'updated_at',
            'approval_steps',
            'can_refer', 'referral_history',
            'department_head_notification_status',
        ]
        read_only_fields = [
            'id', 'days_requested', 'status', 'status_display', 'rm_note', 'reviewer_note',
            'requested_start_date', 'requested_end_date', 'requested_days', 'hr_balance_override', 'hr_override_reason',
            'reviewed_by', 'reviewed_by_name', 'reviewed_at',
            'rm_reviewed_by', 'rm_reviewed_by_name', 'rm_reviewed_at',
            'canonical_employee', 'workflow_instance', 'workflow_status', 'workflow_stage',
            'created_at', 'updated_at', 'leave_type_detail', 'substitute_employee_name',
        ]

    def get_can_review(self, obj):
        from .services.leave_approval import can_review
        request = self.context.get('request')
        return bool(request and can_review(obj, request.user))

    def get_status_display(self, obj):
        return 'Pending Approval' if obj.status in ('PENDING', 'RM_APPROVED') else obj.get_status_display()

    def get_can_refer(self, obj):
        return bool(obj.workflow_instance_id and self.get_can_review(obj))

    def get_referral_history(self, obj):
        if not obj.workflow_instance_id:
            return []
        return [{'id': str(event.pk), 'stage': event.stage_code, 'actor_id': event.actor_id,
                 'approver_id': event.metadata.get('approver_id'), 'actor': event.metadata.get('actor_name'),
                 'approver': event.metadata.get('approver_name'), 'at': event.created_at, 'note': event.note}
                for event in obj.workflow_instance.events.filter(event_type='referred').order_by('created_at', 'pk')]

    def get_approval_steps(self, obj):
        if not obj.workflow_instance_id:
            return []
        instance = obj.workflow_instance
        tasks = {task.stage_id: task for task in instance.tasks.select_related('assigned_to', 'decided_by')}
        result = []
        for stage in instance.definition.stages.order_by('sequence'):
            task = tasks.get(stage.pk)
            actor = task.decided_by or task.assigned_to if task else None
            result.append({'code': stage.code, 'title': stage.name,
                'detail': actor.get_full_name() or actor.email if actor else stage.name,
                'at': task.decided_at if task else None, 'note': task.decision_note if task else '',
                'complete': bool(task and task.status == 'approved'),
                'rejected': bool(task and task.status == 'rejected'),
                'active': instance.status == 'pending' and instance.current_stage_id == stage.pk})
        return result

    def get_department_head_notification_status(self, obj):
        if not obj.workflow_instance_id:
            return None
        event = obj.workflow_instance.events.filter(event_type__in=['department_head_notice', 'department_head_notice_result']).order_by('-created_at').first()
        return event.metadata.get('status') if event else None

    def get_employee_photo_url(self, obj):
        from types import SimpleNamespace
        from apps.rbac.models import UserProfile
        from apps.rbac.serializers import _profile_photo_url
        from .services.leave_approval import employee_for_request
        employee = employee_for_request(obj)
        user_id = obj.employee_id or (employee.user_id if employee else None)
        profile = UserProfile.objects.select_related('canonical_employee', 'user__employee_master').filter(user_id=user_id, is_deleted=False).first() if user_id else None
        if profile:
            return _profile_photo_url(self, profile)
        # Employees without a legacy profile may still have a canonical photo.
        return _profile_photo_url(self, SimpleNamespace(
            canonical_employee=employee, canonical_employee_id=employee.pk if employee else None,
            user=obj.employee, profile_photo=None,
        ))

    def get_employee_profile_id(self, obj):
        from apps.rbac.models import UserProfile
        from .services.leave_approval import employee_for_request
        user_id = obj.employee_id or getattr(employee_for_request(obj), 'user_id', None)
        if not user_id:
            return None
        return UserProfile.objects.filter(user_id=user_id, is_deleted=False).values_list('id', flat=True).first()

    def get_review_stage(self, obj):
        from .services.leave_approval import manager_for_request
        if obj.status not in ('PENDING', 'RM_APPROVED'):
            return None
        if obj.workflow_instance_id and obj.workflow_instance.current_stage_id:
            return obj.workflow_instance.current_stage.code
        return 'manager_review' if obj.status == 'PENDING' and manager_for_request(obj) else 'hr_review'

    def get_line_manager_name(self, obj):
        from .services.leave_approval import manager_for_request
        if obj.workflow_instance_id and obj.workflow_instance.current_stage_id:
            from .services.leave_approval import task_was_referred
            task = obj.workflow_instance.tasks.filter(stage=obj.workflow_instance.current_stage).select_related('assigned_to').first()
            if task and task.assigned_to and task_was_referred(task):
                return task.assigned_to.get_full_name() or task.assigned_to.email or task.assigned_to.username
        if obj.leave_type.code == 'FU' and obj.workflow_instance_id and obj.workflow_instance.current_stage_id:
            stage = obj.workflow_instance.current_stage
            task = obj.workflow_instance.tasks.filter(stage=stage).select_related('assigned_to').first()
            return (task.assigned_to.get_full_name() or task.assigned_to.email) if task and task.assigned_to else stage.name
        manager = manager_for_request(obj)
        if not manager:
            return None
        if manager.user_id:
            return manager.user.get_full_name() or manager.user.username
        return f'{manager.first_name} {manager.last_name}'.strip() or None

    def get_reviewed_by_name(self, obj):
        if obj.reviewed_by:
            return (
                f'{obj.reviewed_by.first_name} {obj.reviewed_by.last_name}'.strip()
                or obj.reviewed_by.email
            )
        return None

    def get_rm_reviewed_by_name(self, obj):
        if obj.rm_reviewed_by:
            return (
                f'{obj.rm_reviewed_by.first_name} {obj.rm_reviewed_by.last_name}'.strip()
                or obj.rm_reviewed_by.email
            )
        return None
    
    def get_substitute_employee_name(self, obj):
        """SOFT-CODED: Return substitute employee display name"""
        if obj.substitute_employee:
            return (
                f'{obj.substitute_employee.first_name} {obj.substitute_employee.last_name}'.strip()
                or obj.substitute_employee.email
            )
        return obj.substitute_name or None

    def get_workflow_status(self, obj):
        return obj.workflow_instance.status if obj.workflow_instance_id else None

    def get_workflow_stage(self, obj):
        instance = obj.workflow_instance if obj.workflow_instance_id else None
        return instance.current_stage.code if instance and instance.current_stage_id else None


# ---------------------------------------------------------------------------
# PublicHoliday
# ---------------------------------------------------------------------------

class PublicHolidaySerializer(serializers.ModelSerializer):
    """Full read/write serializer for PublicHoliday.

    HR Managers can create, update, and deactivate holidays.
    The created_by and updated_by fields are set automatically in the
    ViewSet perform_create / perform_update hooks -- never accepted from the
    request body (prevents spoofing).
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    updated_by_name = serializers.SerializerMethodField(read_only=True)
    region_display  = serializers.CharField(source='get_region_display', read_only=True)
    source_display  = serializers.CharField(source='get_source_display', read_only=True)

    class Meta:
        model  = PublicHoliday
        fields = [
            'id', 'date', 'name', 'name_ar', 'region', 'region_display',
            'source', 'source_display', 'note', 'is_active',
            'created_by', 'created_by_name', 'updated_by', 'updated_by_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by', 'updated_by']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f'{obj.created_by.first_name} {obj.created_by.last_name}'.strip() or obj.created_by.email
        return None

    def get_updated_by_name(self, obj):
        if obj.updated_by:
            return f'{obj.updated_by.first_name} {obj.updated_by.last_name}'.strip() or obj.updated_by.email
        return None


# ---------------------------------------------------------------------------
# AttendanceOverride
# ---------------------------------------------------------------------------

class AttendanceOverrideSerializer(serializers.ModelSerializer):
    """Full read/write serializer for AttendanceOverride.

    created_by is stamped automatically in the ViewSet -- never accepted
    from the client.  is_active defaults to True and can only be set to
    False (deactivation); deletion is intentionally not supported.
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    reason_display  = serializers.CharField(source='get_reason_display', read_only=True)

    class Meta:
        model  = AttendanceOverride
        fields = [
            'id', 'employee_code', 'employee_name', 'date',
            'original_hours', 'override_hours',
            'reason', 'reason_display', 'note', 'is_active',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f'{obj.created_by.first_name} {obj.created_by.last_name}'.strip() or obj.created_by.email
        return None

# -----------------------------------------------------------------------------
# PublicHoliday
# -----------------------------------------------------------------------------

class PublicHolidaySerializer(serializers.ModelSerializer):
    """Full read/write serializer for PublicHoliday.

    HR Managers can create, update, and deactivate holidays.
    The `created_by` and `updated_by` fields are set automatically in the
    ViewSet's perform_create / perform_update hooks � never accepted from the
    request body (prevents spoofing).
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    updated_by_name = serializers.SerializerMethodField(read_only=True)
    region_display  = serializers.CharField(source='get_region_display', read_only=True)
    source_display  = serializers.CharField(source='get_source_display', read_only=True)

    class Meta:
        model  = PublicHoliday
        fields = [
            'id', 'date', 'name', 'name_ar', 'region', 'region_display',
            'source', 'source_display', 'note', 'is_active',
            'created_by', 'created_by_name', 'updated_by', 'updated_by_name',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by', 'updated_by']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f'{obj.created_by.first_name} {obj.created_by.last_name}'.strip() or obj.created_by.email
        return None

    def get_updated_by_name(self, obj):
        if obj.updated_by:
            return f'{obj.updated_by.first_name} {obj.updated_by.last_name}'.strip() or obj.updated_by.email
        return None


# -----------------------------------------------------------------------------
# SalaryComponent
# -----------------------------------------------------------------------------

class SalaryComponentSerializer(serializers.ModelSerializer):
    created_by_name  = serializers.SerializerMethodField(read_only=True)
    category_display = serializers.CharField(source='get_category_display', read_only=True)

    class Meta:
        model  = SalaryComponent
        fields = [
            'id', 'code', 'name', 'category', 'category_display',
            'is_taxable', 'description', 'is_active',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f'{obj.created_by.first_name} {obj.created_by.last_name}'.strip() or obj.created_by.email
        return None


# -----------------------------------------------------------------------------
# EmployeeSalaryStructure
# -----------------------------------------------------------------------------

class EmployeeSalaryStructureSerializer(serializers.ModelSerializer):
    status_display    = serializers.CharField(source='get_status_display', read_only=True)
    currency_display  = serializers.CharField(source='get_currency_display', read_only=True)
    created_by_name   = serializers.SerializerMethodField(read_only=True)
    submitted_by_name = serializers.SerializerMethodField(read_only=True)
    reviewed_by_name  = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model  = EmployeeSalaryStructure
        fields = [
            'id', 'employee_code', 'employee_name', 'department',
            'effective_date', 'currency', 'currency_display',
            'basic_salary', 'components',
            'total_gross', 'total_deductions', 'net_salary',
            'status', 'status_display',
            'submitted_by', 'submitted_by_name', 'submitted_at',
            'reviewed_by', 'reviewed_by_name', 'reviewed_at', 'reviewer_note',
            'is_active', 'superseded_by',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'total_gross', 'total_deductions', 'net_salary',
            'submitted_by', 'submitted_at',
            'reviewed_by', 'reviewed_at',
            'created_by', 'created_at', 'updated_at',
        ]

    def _user_name(self, user):
        if not user:
            return None
        return f'{user.first_name} {user.last_name}'.strip() or user.email

    def get_created_by_name(self, obj):
        return self._user_name(obj.created_by)

    def get_submitted_by_name(self, obj):
        return self._user_name(obj.submitted_by)

    def get_reviewed_by_name(self, obj):
        return self._user_name(obj.reviewed_by)


# -----------------------------------------------------------------------------
# SalaryHistory
# -----------------------------------------------------------------------------

class SalaryHistorySerializer(serializers.ModelSerializer):
    approved_by_name = serializers.SerializerMethodField(read_only=True)

    class Meta:
        model  = SalaryHistory
        fields = [
            'id', 'employee_code', 'employee_name', 'change_date',
            'previous_basic', 'new_basic',
            'previous_net', 'new_net', 'change_percent',
            'change_reason',
            'structure', 'approved_by', 'approved_by_name',
            'created_at',
        ]
        read_only_fields = ['id', 'created_at']

    def get_approved_by_name(self, obj):
        if obj.approved_by:
            return f'{obj.approved_by.first_name} {obj.approved_by.last_name}'.strip() or obj.approved_by.email
        return None

class AttendanceOverrideSerializer(serializers.ModelSerializer):
    """Full read/write serializer for AttendanceOverride.

    `created_by` is stamped automatically in the ViewSet � never accepted
    from the client.  `is_active` defaults to True and can only be set to
    False (deactivation); deletion is intentionally not supported.
    """
    created_by_name = serializers.SerializerMethodField(read_only=True)
    reason_display  = serializers.CharField(source='get_reason_display', read_only=True)

    class Meta:
        model  = AttendanceOverride
        fields = [
            'id', 'employee_code', 'employee_name', 'date',
            'original_hours', 'override_hours',
            'reason', 'reason_display', 'note', 'is_active',
            'created_by', 'created_by_name', 'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'created_at', 'updated_at', 'created_by']

    def get_created_by_name(self, obj):
        if obj.created_by:
            return f'{obj.created_by.first_name} {obj.created_by.last_name}'.strip() or obj.created_by.email
        return None


# ─────────────────────────────────────────────────────────────────────────────
# DailyWorkLog
# ─────────────────────────────────────────────────────────────────────────────
from .models import DailyWorkLog  # noqa: E402


class DailyWorkLogSerializer(serializers.ModelSerializer):
    can_approve = serializers.SerializerMethodField()

    def get_can_approve(self, obj):
        from .views import DailyWorkLogViewSet
        request = self.context.get('request')
        return bool(request and DailyWorkLogViewSet._can_approve(request.user, obj))
    user_full_name       = serializers.SerializerMethodField(read_only=True)
    priority_display     = serializers.CharField(source='get_priority_display',         read_only=True)
    status_display       = serializers.CharField(source='get_status_display',           read_only=True)
    approval_status_display = serializers.CharField(source='get_approval_status_display', read_only=True)
    approved_by_name     = serializers.SerializerMethodField(read_only=True)
    submitted_to_role_display = serializers.CharField(source='get_submitted_to_role_display', read_only=True)

    class Meta:
        model  = DailyWorkLog
        fields = [
            'id', 'user', 'user_full_name',
            'log_date', 'task_title', 'project_category',
            'hours_spent', 'priority', 'priority_display',
            'status', 'status_display',
            'notes', 's3_export_key',
            # approval
            'approval_status', 'approval_status_display', 'can_approve',
            'approved_by', 'approved_by_name', 'approved_at', 'approval_note',
            # routing
            'submitted_to_role', 'submitted_to_role_display',
            'created_at', 'updated_at',
        ]
        read_only_fields = [
            'id', 'user', 'user_full_name',
            's3_export_key', 'created_at', 'updated_at',
            'priority_display', 'status_display',
            'approval_status', 'approval_status_display',
            'approved_by', 'approved_by_name', 'approved_at', 'approval_note',
            'submitted_to_role_display',
        ]

    def get_user_full_name(self, obj):
        u = obj.user
        return f'{u.first_name} {u.last_name}'.strip() or u.email

    def get_approved_by_name(self, obj):
        if obj.approved_by:
            return f'{obj.approved_by.first_name} {obj.approved_by.last_name}'.strip() or obj.approved_by.email
        return None
