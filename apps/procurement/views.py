"""
Procurement Management Views
API endpoints for procurement workflows
"""

from rest_framework import viewsets, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated
from rest_framework.pagination import PageNumberPagination
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.fields import empty
from django.core.exceptions import ValidationError as DjangoValidationError

# RBAC - Module-level access control (soft-coded)
from apps.rbac.permissions import HasModuleAccess
from apps.rbac.approval_eligibility import guarded_business_approval
from django.db.models import Q, Count, Sum, Avg, Prefetch
from django.utils import timezone
from datetime import timedelta
from apps.core.project_models import Project as CoreProject
from .services.document_filenames import build_procurement_pdf_filename
from .services.requisition_word_export import build_purchase_requisition_docx, DOCX_MIME_TYPE
from .services.requisition_rich_text import plain_text
from .services.employee_display import normalize_ceo_workflow
from .services.purchase_order_exports import (
    build_purchase_order_docx,
    build_purchase_order_pdf,
)

from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from django.db import models as django_models
from django.http import HttpResponse
from reportlab.lib.pagesizes import letter
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, HRFlowable, Flowable
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import inch
import io
import json

class RADAILogoMark(Flowable):
    """Resolution-independent RADAI mark for controlled PDF exports."""

    def __init__(self, size=42):
        super().__init__()
        self.width = size
        self.height = size

    def draw(self):
        canvas = self.canv
        scale = self.width / 60
        canvas.saveState()
        canvas.setStrokeColor(colors.HexColor('#2B3A55'))
        canvas.setLineWidth(7 * scale)
        canvas.setLineCap(1)
        canvas.setLineJoin(1)

        outer = canvas.beginPath()
        outer.moveTo(8 * scale, 8 * scale)
        outer.lineTo(52 * scale, 8 * scale)
        outer.lineTo(52 * scale, 52 * scale)
        canvas.drawPath(outer, stroke=1, fill=0)

        diagonal = canvas.beginPath()
        diagonal.moveTo(8 * scale, 8 * scale)
        diagonal.lineTo(34 * scale, 35 * scale)
        canvas.drawPath(diagonal, stroke=1, fill=0)
        canvas.restoreState()

from .models import (
    Vendor, 
    PurchaseRequisition, 
    PurchaseOrder, 
    Receipt, 
    PODocument, 
    PROCUREMENT_CATEGORIES,
    # Master database models
    Project,
    Budget,
    CostCenter,
    ProcurementReportingSnapshot,
)
from .serializers import (
    VendorSerializer,
    VendorICVSerializer,
    PurchaseRequisitionSerializer,
    PurchaseOrderSerializer,
    ReceiptSerializer,
    ProcurementCategorySerializer,
    PODocumentSerializer,
    PODocumentReviewSerializer,
    PODocumentReconcileSerializer,
    # Master database serializers
    ProjectListSerializer,
    ProjectDetailSerializer,
    CostCenterSerializer,
    BudgetSerializer,
)
from .services.requisition_workflow import RequisitionWorkflowService
from .services.requisition_budget import requisition_budget
from .services.requisition_conversion import RequisitionConversionService
from .services.purchase_order_numbering import PurchaseOrderNumberService
from .services.purchase_order_approvals import _entry_matches_user, pending_entries_for, record_decision
from .services.requisition_status import canonicalize_pr_status, stored_values_for
from .services.project_relationships import (
    build_project_reconciliation_payload,
    resolve_invoice_purchase_order,
    resolve_project_relationship,
    save_project_relationship_exception,
)
from .services.governed_dashboard import RECORD_MODULES, RECORD_SETS, build_dashboard, build_records, create_snapshot
from apps.project_control.access import CommercialModulePermission


class ProcurementGovernanceViewSet(viewsets.ViewSet):
    """Governed command centre and immutable reporting snapshots."""

    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement'

    @action(detail=False, methods=['get'], url_path='dashboard')
    def dashboard(self, request):
        try:
            access = self._record_access(request)
            return Response({**build_dashboard(request.user, request.query_params, access=access), 'access': access})
        except ValueError as exc:
            raise ValidationError({'detail': str(exc)}) from exc

    @staticmethod
    def _record_access(request):
        from apps.rbac.action_policy import request_action_allowed
        return {kind: request_action_allowed(request, module, 'read') for kind, module in RECORD_MODULES.items()}

    @action(detail=False, methods=['get'], url_path='records')
    def records(self, request):
        """The documents behind one dashboard number, for people who may open them."""
        kind = RECORD_SETS.get(request.query_params.get('set') or '', (None, None))[0]
        if kind and not self._record_access(request)[kind]:
            raise PermissionDenied('Your account does not have access to these records.')
        try:
            return Response(build_records(request.user, request.query_params))
        except ValueError as exc:
            raise ValidationError({'detail': str(exc)}) from exc

    @action(detail=False, methods=['get', 'post'], url_path='snapshots')
    def snapshots(self, request):
        if request.method == 'POST':
            try:
                snapshot = create_snapshot(request.user, request.data)
            except ValueError as exc:
                raise ValidationError({'detail': str(exc)}) from exc
            return Response(self._snapshot_payload(snapshot, include_payload=True), status=status.HTTP_201_CREATED)

        snapshots = ProcurementReportingSnapshot.objects.select_related('created_by')[:50]
        return Response({'results': [self._snapshot_payload(item) for item in snapshots]})

    def retrieve(self, request, pk=None):
        try:
            snapshot = ProcurementReportingSnapshot.objects.select_related('created_by').get(pk=pk)
        except ProcurementReportingSnapshot.DoesNotExist as exc:
            raise ValidationError({'detail': 'Procurement reporting snapshot was not found.'}) from exc
        return Response(self._snapshot_payload(snapshot, include_payload=True))

    @staticmethod
    def _snapshot_payload(snapshot, include_payload=False):
        result = {
            'id': str(snapshot.id),
            'schema_version': snapshot.schema_version,
            'definition_version': snapshot.definition_version,
            'scope': snapshot.scope,
            'period_start': snapshot.period_start,
            'period_end': snapshot.period_end,
            'reporting_currency': snapshot.reporting_currency or None,
            'checksum': snapshot.checksum,
            'created_at': snapshot.created_at,
            'created_by': snapshot.created_by.get_full_name() if snapshot.created_by else None,
        }
        if include_payload:
            result['payload'] = snapshot.payload
            result['calculations'] = list(snapshot.calculations.values(
                'metric_key', 'definition_version', 'inputs', 'result', 'calculated_at'
            ))
        return result

# Soft-coded pagination for vendor list - supports large page_size
class VendorPagination(PageNumberPagination):
    """
    Custom pagination for vendors allowing larger page sizes
    Supports page_size query parameter up to 10000 records
    """
    page_size = 100  # Default page size
    page_size_query_param = 'page_size'  # Allow client to set page_size via query param
    max_page_size = 10000  # Maximum allowed page_size


class VendorViewSet(viewsets.ModelViewSet):
    """
    ViewSet for Vendor management
    
    =��� SECURITY: Requires 'procurement_vendors' module access (soft-coded from rbac_config.py)
    """
    
    queryset = Vendor.objects.all().order_by('-created_at')
    serializer_class = VendorSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement_vendors'
    pagination_class = VendorPagination  # Use custom pagination
    
    def get_queryset(self):
        queryset = super().get_queryset()
        
        # Filter by status
        status_filter = self.request.query_params.get('status', None)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        # Filter by rating
        rating_filter = self.request.query_params.get('rating', None)
        if rating_filter:
            queryset = queryset.filter(rating=rating_filter)
        
        # Search
        search = self.request.query_params.get('search', None)
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) |
                Q(vendor_code__icontains=search) |
                Q(email__icontains=search)
            )
        
        return queryset
    
    @action(detail=True, methods=['post'])
    def rate_vendor(self, request, pk=None):
        """Update vendor rating"""
        vendor = self.get_object()
        rating = request.data.get('rating')
        notes = request.data.get('notes', '')
        
        if rating not in [1, 2, 3, 4, 5]:
            return Response(
                {'error': 'Rating must be between 1 and 5'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        vendor.rating = rating
        if notes:
            vendor.performance_notes = notes
        vendor.save()
        
        return Response({'message': 'Vendor rating updated successfully'})
    
    @action(detail=False, methods=['get'])
    def top_vendors(self, request):
        """Get top-rated vendors"""
        top_vendors = self.get_queryset().filter(
            status='active',
            rating__gte=4
        ).order_by('-rating', 'name')[:10]
        
        serializer = self.get_serializer(top_vendors, many=True)
        return Response(serializer.data)


class PurchaseRequisitionViewSet(viewsets.ModelViewSet):
    business_approval_actions = {
        'approve', 'reject', 'pm_approve', 'pm_reject', 'vp_approve', 'vp_reject',
        'eng_manager_approve', 'eng_manager_reject', 'manager_projects_approve',
        'manager_projects_reject', 'process_dynamic_approval', 'process_dynamic_rejection',
    }
    """
    ViewSet for Purchase Requisition management
    
    Features:
    - Multi-part file upload to S3
    - Two-tier approval workflow (PM G�� VP)
    - Advanced filtering and search
    - PDF generation aligned with template
    
    =��� SECURITY: Requires 'procurement_requisitions' module access (soft-coded from rbac_config.py)
    """
    
    queryset = PurchaseRequisition.objects.select_related(
        'issued_by',
        'vendor',
        'enterprise_project',
        'requested_by',
        'approved_by',
        'pm_name',
        'eng_manager_name',
        'manager_projects_name',
        'vp_op_name',
    ).prefetch_related(Prefetch('purchase_orders', queryset=PurchaseOrder.objects.select_related('vendor'))).order_by('-created_at')
    serializer_class = PurchaseRequisitionSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement_requisitions'
    parser_classes = [FormParser, MultiPartParser, JSONParser]

    def get_permissions(self):
        # The guard and workflow service enforce record-specific access.
        approval_actions = {
            'retrieve',
            'uploaded_document_content',
            'approval_record_pdf',
            'pending_for_me',
            'pm_approve',
            'pm_reject',
            'vp_approve',
            'vp_reject',
            'eng_manager_approve',
            'eng_manager_reject',
            'manager_projects_approve',
            'manager_projects_reject',
            'process_dynamic_approval',
            'process_dynamic_rejection',
        }
        if getattr(self, 'action', None) in approval_actions:
            return [IsAuthenticated()]

        # Conversion creates a Purchase Order and therefore requires order
        # module access in addition to authentication.
        if getattr(self, 'action', None) in {'convert_to_po', 'link_purchase_order'}:
            self.module_required = 'procurement_orders'
        return super().get_permissions()

    def record_scoped_approval_allowed(self, request, module):
        """Authorize the assigned employee's decision on the active PR stage."""
        from .services.approval_eligibility import MODULE_PR

        if module != MODULE_PR or self.action not in self.business_approval_actions:
            return False
        pr = self.get_object()
        pr = PurchaseRequisition.objects.select_for_update().get(pk=pr.pk)
        return RequisitionWorkflowService.can_approve(pr, request.user)

    def retrieve(self, request, *args, **kwargs):
        pr = self.get_object()
        self._check_requisition_read_access(request, pr)
        return Response(self.get_serializer(pr).data)

    def _check_requisition_read_access(self, request, pr):
        """Original source bytes share the recommendation's read access."""
        has_module = HasModuleAccess().has_permission(request, self)
        is_owner = pr.issued_by_id == request.user.id or pr.requested_by_id == request.user.id
        is_assigned = any(
            RequisitionWorkflowService._stage_matches_user(stage, request.user)
            for stage in (pr.approval_workflow_config or [])
        )
        if not (has_module or is_owner or is_assigned):
            raise PermissionDenied('You are not assigned to this Purchase Requisition.')

    @action(detail=True, methods=['get'], url_path='approval-record-pdf')
    def approval_record_pdf(self, request, pk=None):
        """Show the original PR followed by its uploaded or RADAI-generated PO."""
        from django.http import FileResponse
        from .services.requisition_approval_record import build_requisition_approval_record_pdf

        content, filename, metadata = build_requisition_approval_record_pdf(self.get_object(), request, include_metadata=True)
        response = FileResponse(io.BytesIO(content), content_type='application/pdf',
                                as_attachment=False, filename=filename)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        response['X-Approval-Record-PO-Source'] = metadata['po_source']
        response['X-Approval-Record-PR-Source'] = 'uploaded_original'
        if metadata['attachment_warning_count']:
            response['X-PO-Attachment-Warnings'] = str(metadata['attachment_warning_count'])
        return response

    @action(detail=True, methods=['get'], url_path=r'uploaded-documents/(?P<document_id>\d+)/content')
    def uploaded_document_content(self, request, pk=None, document_id=None):
        """Return saved original bytes for authenticated browser blob previews."""
        from botocore.exceptions import ClientError
        from django.core.files.storage import default_storage
        from django.http import FileResponse
        from .services.requisition_source_documents import requisition_original_source

        pr = self.get_object()
        self._check_requisition_read_access(request, pr)
        source = requisition_original_source(pr, document_id)
        unavailable = {'error': 'The uploaded PR PDF is unavailable.'}
        if not source:
            return Response(unavailable, status=status.HTTP_404_NOT_FOUND)
        try:
            stored_file = default_storage.open(source['storage_key'], 'rb')
        except FileNotFoundError:
            return Response(unavailable, status=status.HTTP_404_NOT_FOUND)
        except ClientError as error:
            if str(error.response.get('Error', {}).get('Code')) in {'NoSuchKey', 'NotFound', '404'}:
                return Response(unavailable, status=status.HTTP_404_NOT_FOUND)
            return Response({'error': 'The uploaded PR PDF could not be loaded. Please retry.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except Exception:
            return Response({'error': 'The uploaded PR PDF could not be loaded. Please retry.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        response = FileResponse(stored_file, content_type='application/pdf', as_attachment=False, filename=source['filename'])
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    def get_queryset(self):
        queryset = super().get_queryset()
        
        # Filter by status
        status_filter = self.request.query_params.get('status', None)
        if status_filter:
            queryset = queryset.filter(status__in=stored_values_for(status_filter))
        
        # Filter by priority
        priority_filter = self.request.query_params.get('priority', None)
        if priority_filter:
            queryset = queryset.filter(priority=priority_filter)
        
        # Filter by department
        department = self.request.query_params.get('department', None)
        if department:
            queryset = queryset.filter(department=department)
        
        # Filter by project
        project_filter = self.request.query_params.get('project', None)
        if project_filter:
            queryset = queryset.filter(project__icontains=project_filter)
        
        # Filter by approval status
        pm_approval = self.request.query_params.get('pm_approval_status', None)
        if pm_approval:
            queryset = queryset.filter(pm_approval_status=pm_approval)
        
        vp_approval = self.request.query_params.get('vp_op_approval_status', None)
        if vp_approval:
            queryset = queryset.filter(vp_op_approval_status=vp_approval)
        
        # Search across multiple fields
        search = self.request.query_params.get('search', None)
        if search:
            queryset = queryset.filter(
                Q(pr_number__icontains=search) |
                Q(title__icontains=search) |
                Q(product_service__icontains=search) |
                Q(description_reason__icontains=search) |
                Q(supplier_name__icontains=search) |
                Q(project_department__icontains=search)
            )
        
        return queryset

    def _enforce_owner_mutation(self, pr, *, deletable=False):
        if (
            str(pr.issued_by_id) != str(self.request.user.id)
            and not RequisitionWorkflowService._is_super_admin(self.request.user)
        ):
            raise PermissionDenied(
                'Only the requisition issuer may delete this requisition.' if deletable
                else 'Purchase Requisition update permission is required to modify a requisition issued by a colleague.')

        if deletable:
            return

        # Procurement may correct a requisition at any lifecycle status. The
        # serializer still protects workflow decisions and other audit fields.

    def _enforce_team_mutation(self, pr):
        """Issuer, or any colleague whose role grants requisition updates."""
        if not RequisitionWorkflowService.can_maintain(pr, self.request.user):
            raise PermissionDenied(
                'Purchase Requisition update permission is required to modify a requisition issued by a colleague.')

    def update(self, request, *args, **kwargs):
        # A module-wide update grant includes correcting pending assignments.
        # Deletion and cancellation remain with the issuer.
        from apps.rbac.action_policy import request_action_allowed
        if not request_action_allowed(request, 'procurement_requisitions', 'update'):
            self._enforce_owner_mutation(self.get_object())
        return super().update(request, *args, **kwargs)

    @action(detail=True, methods=['post'], url_path='source-approvals')
    def source_approvals(self, request, pk=None):
        """Review only incomplete evidence from this PR's original signed PDF."""
        from .services.requisition_source_approvals import edit_requisition_source_approval
        from .services.pr_source_approval_review import SourceApprovalReviewError

        pr = self.get_object()
        self._enforce_team_mutation(pr)
        try:
            updated = edit_requisition_source_approval(pr.pk, request.user, request.data)
        except SourceApprovalReviewError as exc:
            raise ValidationError({'error': str(exc)}) from exc
        return Response(self.get_serializer(updated).data)

    @action(detail=True, methods=['post'], url_path='source-review')
    def source_review(self, request, pk=None):
        from apps.rbac.action_policy import request_action_allowed
        from .services.pr_source_review_commands import edit_requisition_source_review
        from .services.pr_source_approval_review import SourceApprovalReviewError

        if not request_action_allowed(request, 'procurement_requisitions', 'update'):
            raise PermissionDenied('Purchase requisition update permission is required to change its source review.')
        pr = self.get_object()
        self._enforce_team_mutation(pr)
        try:
            updated = edit_requisition_source_review(pr.pk, request.user, request.data)
        except SourceApprovalReviewError as exc:
            raise ValidationError({'error': str(exc)}) from exc
        return Response(self.get_serializer(updated).data)

    def destroy(self, request, *args, **kwargs):
        from .services.procurement_lifecycle import delete_requisition

        requisition = self.get_object()
        self._enforce_owner_mutation(requisition, deletable=True)
        delete_requisition(requisition.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)
    
    def create(self, request, *args, **kwargs):
        """Create PR with file upload support"""
        files = request.FILES.getlist('attachments_files', [])
        
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        
        if files:
            serializer.validated_data['attachments_files'] = files
        
        self.perform_create(serializer)
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    @action(
        detail=False,
        methods=['post'],
        url_path='import-excel',
        parser_classes=[MultiPartParser, FormParser],
    )
    def import_excel(self, request):
        """Preview or import Purchase Requisitions from an Excel register."""
        excel_file = request.FILES.get('file')
        if not excel_file:
            return Response(
                {'error': 'No Excel file provided. Use multipart field "file".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        dry_run = str(request.data.get('dry_run', 'true')).strip().lower() not in {
            'false', '0', 'no',
        }

        from .services.pr_excel_import import (
            PRExcelImportError,
            import_pr_workbook,
        )

        try:
            result = import_pr_workbook(
                excel_file,
                user=request.user,
                dry_run=dry_run,
            )
        except PRExcelImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        if not dry_run and result['ready_rows'] > 0 and result['created_count'] == 0:
            result['error'] = (
                'No Purchase Requisitions were created. Review the row errors and '
                'company database configuration before retrying.'
            )
            return Response(result, status=status.HTTP_422_UNPROCESSABLE_ENTITY)

        response_status = status.HTTP_200_OK if dry_run else status.HTTP_201_CREATED
        return Response(result, status=response_status)

    @action(
        detail=False,
        methods=['post'],
        url_path='import-signed-pdf',
        parser_classes=[MultiPartParser, FormParser],
    )
    def import_signed_pdf(self, request):
        """Review a signed PR PDF, then update or explicitly create its record."""
        pdf_file = request.FILES.get('file')
        if not pdf_file:
            return Response(
                {'error': 'Select a signed Purchase Requisition PDF to import.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if pdf_file.size > 15 * 1024 * 1024:
            return Response({'error': 'PDF file must not exceed 15 MB.'}, status=status.HTTP_400_BAD_REQUEST)

        po_file = request.FILES.get('po_file')
        if po_file and po_file.size > 15 * 1024 * 1024:
            return Response({'error': 'PO PDF file must not exceed 15 MB.'}, status=status.HTTP_400_BAD_REQUEST)
        from apps.rbac.action_policy import request_action_allowed
        from .services.signed_po_pdf_import import SignedPOImportError
        from .services.po_pdf_approval import POApprovalPreviewError
        from .services.pr_source_approval_review import SourceApprovalReviewError
        from .services.signed_pr_pdf_import import (
            SignedPRImportError,
            SignedPRStorageError,
            import_signed_pr_pdf,
            preview_signed_pr_pdf,
        )
        approvals = {
            key: str(request.data.get(f'{key}_name', '')).strip()
            for key in ('pm', 'moe', 'mop', 'vp')
        }
        approvals = {key: value for key, value in approvals.items() if value}
        try:
            pdf_bytes = pdf_file.read()
            expected_pr_number = str(request.data.get('expected_pr_number', '')).strip()
            bound_pr = None
            if request.data.get('originating_pr_id'):
                from .services.signed_po_pdf_import import _originating_requisition
                from .services.procurement_lifecycle import ProcurementDeleteConflict
                bound_pr = _originating_requisition(request.data['originating_pr_id'], lock=False)
                if expected_pr_number and expected_pr_number.casefold() != bound_pr.pr_number.casefold():
                    raise ProcurementDeleteConflict('Keep the originating purchase recommendation selected for these PDFs.')
                expected_pr_number = bound_pr.pr_number
            if str(request.data.get('preview_only', '')).lower() in {'1', 'true', 'yes'}:
                if po_file:
                    if not (request_action_allowed(request, 'procurement_orders', 'read')
                            or request_action_allowed(request, 'procurement_orders', 'create')):
                        raise PermissionDenied('Purchase order access is required to preview the PO PDF.')
                    from .services.paired_signed_import import preview_signed_pair
                    result = preview_signed_pair(pdf_bytes, po_file.read(), pr_filename=pdf_file.name,
                                                 po_filename=po_file.name, expected_pr_number=expected_pr_number)
                else:
                    result = preview_signed_pr_pdf(
                        pdf_bytes,
                        filename=pdf_file.name,
                        expected_pr_number=expected_pr_number,
                    )
                if bound_pr:
                    result.update(bound_pr_number=bound_pr.pr_number, originating_pr_id=str(bound_pr.pk))
                return Response(result, status=status.HTTP_200_OK)

            raw_overrides = request.data.get('manual_overrides', '')
            try:
                manual_overrides = json.loads(raw_overrides) if raw_overrides else None
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SignedPRImportError('Manual corrections must be a valid JSON object.') from exc
            if manual_overrides is not None and not isinstance(manual_overrides, dict):
                raise SignedPRImportError('Manual corrections must be a JSON object.')

            raw_signature_overrides = request.data.get('manual_signature_overrides', '')
            try:
                manual_signature_overrides = json.loads(raw_signature_overrides) if raw_signature_overrides else None
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise SignedPRImportError('Manual signature verification must be a valid JSON object.') from exc

            source_review_options = {}
            for field in ('source_approval_review', 'expected_source_approval_review', 'reviewed_project_references', 'source_row_corrections'):
                if field in request.data:
                    try:
                        source_review_options[field] = json.loads(request.data[field])
                    except (TypeError, ValueError, json.JSONDecodeError) as exc:
                        raise SignedPRImportError(f'{field} must be valid JSON.') from exc

            create_value = str(request.data.get('create_new', 'false')).strip().lower()
            if create_value not in {'true', 'false', '1', '0'}:
                raise SignedPRImportError('Create recommendation must be true or false.')
            attach_value = str(request.data.get('attach_only', 'true' if expected_pr_number and create_value in {'false', '0'} else 'false')).strip().lower()
            if attach_value not in {'true', 'false', '1', '0'}:
                raise SignedPRImportError('Attach signed document must be true or false.')
            if bound_pr:
                create_value, attach_value = 'false', 'true'
                if not request_action_allowed(request, 'procurement_requisitions', 'update'):
                    raise PermissionDenied('Purchase requisition update permission is required to attach this PR PDF.')
            if (source_review_options and create_value in {'false', '0'}
                    and not request_action_allowed(request, 'procurement_requisitions', 'update')):
                raise PermissionDenied('Purchase requisition update permission is required to change its source signatory review.')

            pr_options = {
                'approvals': approvals, 'signatures_verified': None,
                'approval_date': str(request.data.get('approval_date', '')).strip(),
                'expected_pr_number': expected_pr_number, 'manual_overrides': manual_overrides,
                'manual_signature_overrides': manual_signature_overrides,
                'create_new': create_value in {'true', '1'}, 'attach_only': attach_value in {'true', '1'},
                **source_review_options,
            }
            if po_file:
                from .services.paired_signed_import import import_signed_pair
                raw_po_fields = request.data.get('po_reviewed_fields', '')
                try:
                    po_fields = json.loads(raw_po_fields) if raw_po_fields else None
                except (TypeError, ValueError) as exc:
                    raise SignedPRImportError('PO corrections must be a valid JSON object.') from exc
                if po_fields is not None:
                    review = PODocumentReviewSerializer(data=po_fields)
                    review.is_valid(raise_exception=True)
                    po_fields = review.validated_data
                po_evidence = {
                    key: str(request.data.get(f'po_{key}', '')).strip()
                    for key in ('approved_by_name', 'approved_by_title', 'approved_date')
                }
                for key in ('signature_verified', 'stamp_verified'):
                    value = str(request.data.get(f'po_{key}', 'false')).lower().strip()
                    if value not in {'true', 'false', '1', '0'}:
                        raise SignedPRImportError('PO signature and stamp confirmations must be true or false.')
                    po_evidence[key] = value in {'true', '1'}
                result = import_signed_pair(
                    pdf_bytes, po_file.read(), pr_filename=pdf_file.name, po_filename=po_file.name,
                    request=request, pr_options=pr_options, po_reviewed_fields=po_fields, po_evidence=po_evidence,
                )
            else:
                result = import_signed_pr_pdf(pdf_bytes, filename=pdf_file.name, uploaded_by=request.user, **pr_options)
        except SignedPRStorageError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except (SignedPRImportError, SignedPOImportError, POApprovalPreviewError, SourceApprovalReviewError) as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_201_CREATED if result.get('created') else status.HTTP_200_OK)

    @action(detail=False, methods=['post'])
    def check_pr_number(self, request):
        """
        Check if PR number already exists (for manual entry validation)
        PROCUREMENT DEPARTMENT REQUIREMENT: Alert for duplicate PR numbers
        """
        pr_number = request.data.get('pr_number', '').strip()
        pr_id = request.data.get('pr_id', None)
        
        if not pr_number:
            return Response(
                {'error': 'PR number is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        query = PurchaseRequisition.objects.filter(pr_number__iexact=pr_number)
        if pr_id:
            query = query.exclude(pk=pr_id)
        
        exists = query.exists()
        
        if exists:
            duplicate_pr = query.first()
            return Response({
                'available': False,
                'exists': True,
                'message': f'PR number "{pr_number}" already exists',
                'duplicate_pr': {
                    'id': str(duplicate_pr.id),
                    'pr_number': duplicate_pr.pr_number,
                    'title': duplicate_pr.title or duplicate_pr.product_service,
                    'status': duplicate_pr.status,
                    'created_at': duplicate_pr.created_at.isoformat() if duplicate_pr.created_at else None
                }
            })
        
        return Response({
            'available': True,
            'exists': False,
            'message': f'PR number "{pr_number}" is available'
        })

    def _build_requisition_response(self, pr):
        """Ensure API response contains both status and approval_hierarchy."""
        serializer = self.get_serializer(pr)
        payload = dict(serializer.data)
        payload['status'] = canonicalize_pr_status(pr.status)
        payload['approval_hierarchy'] = payload.get('approval_workflow_config', [])
        payload['convert_to_po_enabled'] = canonicalize_pr_status(pr.status) == 'approved'
        return payload

    @action(detail=False, methods=['get'], url_path='pending-for-me')
    def pending_for_me(self, request):
        """Return only PRs whose current workflow stage is assigned to this approver."""
        active_statuses = set()
        for workflow_status in RequisitionWorkflowService.ACTIVE_REVIEW_STATUSES:
            active_statuses.update(stored_values_for(workflow_status))

        converted_statuses = set(stored_values_for('converted'))
        queryset = self.get_queryset().filter(
            Q(status__in=active_statuses) | Q(status__in=converted_statuses)
        )
        assigned = []

        for pr in queryset:
            if RequisitionWorkflowService.can_approve(pr, request.user):
                assigned.append(pr)

        count = len(assigned)
        if str(request.query_params.get('count_only', '')).lower() == 'true':
            return Response({'count': count, 'pending_count': count})

        try:
            limit = max(1, min(int(request.query_params.get('limit', 50)), 100))
        except (TypeError, ValueError):
            limit = 50

        return Response({
            'count': count,
            'results': self.get_serializer(assigned[:limit], many=True).data,
        })

    @action(detail=True, methods=['post'])
    def pm_approve(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_stage_key='pm',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def pm_reject(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_stage_key='pm',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def vp_approve(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_stage_key='vp',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def vp_reject(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_stage_key='vp',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def eng_manager_approve(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_stage_key='eng_manager',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def eng_manager_reject(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_stage_key='eng_manager',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def manager_projects_approve(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_stage_key='manager_projects',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def manager_projects_reject(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_stage_key='manager_projects',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def process_dynamic_approval(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))

    @action(detail=True, methods=['post'])
    def process_dynamic_rejection(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))

    @action(detail=True, methods=['post'], url_path='resend-missing-approvals')
    def resend_missing_approvals(self, request, pk=None):
        """Request genuine decisions for missing history on a converted PR."""
        pr, count = RequisitionWorkflowService.resend_missing_approvals(pk, request.user)
        payload = self._build_requisition_response(pr)
        payload['message'] = f'{count} missing approval stage(s) reactivated. The current approvers were notified.'
        payload['reactivated_count'] = count
        return Response(payload)
    
    @action(detail=True, methods=['post'])
    def recommend_vendors(self, request, pk=None):
        """AI-powered vendor recommendation based on PR details and historical data"""
        pr = self.get_object()
        
        vendors = Vendor.objects.filter(status='active', rating__gte=3)
        recommendations = []
        
        for vendor in vendors:
            score = 0.0
            reasons = []
            
            if vendor.rating:
                score += (vendor.rating / 5.0) * 0.4
                reasons.append(f"Rating: {vendor.rating}/5")
            
            past_orders = vendor.purchase_orders.count() + vendor.purchase_requisitions.count()
            if past_orders > 0:
                score += min(past_orders / 10.0, 1.0) * 0.3
                reasons.append(f"{past_orders} past orders")
            
            if vendor.is_icv_certified:
                score += 0.15
                reasons.append(f"ICV certified: {vendor.icv_percentage}%")
            
            if vendor.adnoc_approved:
                score += 0.15
                reasons.append("ADNOC approved")
            
            if score > 0.5:
                recommendations.append({
                    'vendor_id': str(vendor.id),
                    'vendor_code': vendor.vendor_code,
                    'vendor_name': vendor.name,
                    'score': round(score, 2),
                    'rating': vendor.rating,
                    'past_orders': past_orders,
                    'icv_certified': vendor.is_icv_certified,
                    'icv_percentage': float(vendor.icv_percentage) if vendor.icv_percentage is not None else None,
                    'adnoc_approved': vendor.adnoc_approved,
                    'reasons': reasons,
                })
        
        recommendations.sort(key=lambda x: x['score'], reverse=True)
        pr.ai_vendor_recommendations = recommendations[:5]
        pr.save()
        
        return Response({
            'message': f'Generated {len(recommendations)} vendor recommendations',
            'recommendations': recommendations[:5]
        })
    
    @action(detail=False, methods=['get'], url_path='vendor-options')
    def vendor_options(self, request):
        """
        Get vendor options for dropdown selection in PR form
        Supports search by name/code and filtering by ID
        """
        from .models import Vendor
        
        # Get query parameters
        search_query = request.query_params.get('q', '').strip()
        vendor_id = request.query_params.get('id', '').strip()
        try:
            limit = int(request.query_params.get('limit', 30))
            limit = min(max(1, limit), 100)  # Clamp between 1 and 100
        except (TypeError, ValueError):
            limit = 30
        
        # Start with active vendors only
        queryset = Vendor.objects.filter(status='active')
        
        # Filter by specific vendor ID if provided
        if vendor_id:
            try:
                queryset = queryset.filter(id=vendor_id)
            except (ValueError, TypeError):
                pass
        # Otherwise filter by search query
        elif search_query:
            queryset = queryset.filter(
                Q(name__icontains=search_query) |
                Q(vendor_code__icontains=search_query) |
                Q(email__icontains=search_query)
            )
        
        # Order by rating and name
        queryset = queryset.order_by('-rating', 'name')[:limit]
        
        # Format response for frontend dropdown
        suggestions = []
        for vendor in queryset:
            suggestions.append({
                'id': vendor.id,
                'name': vendor.name,
                'vendor_code': vendor.vendor_code,
                'email': vendor.email,
                'rating': vendor.rating,
                'status': vendor.status,
                'icv_percentage': float(vendor.icv_percentage) if vendor.icv_percentage is not None else None,
                'icv_expiry_date': vendor.icv_expiry_date.strftime('%Y-%m-%d') if vendor.icv_expiry_date else None,
                'is_icv_certified': vendor.is_icv_certified,
                'adnoc_approved': vendor.adnoc_approved,
            })
        
        return Response({
            'suggestions': suggestions,
            'count': len(suggestions)
        })

    @action(detail=False, methods=['patch'], url_path='vendor-icv')
    def vendor_icv(self, request):
        """Record missing ICV data without granting full vendor-master access."""
        vendor_id = request.data.get('vendor_id')
        if not vendor_id:
            return Response({'vendor_id': 'Select a vendor.'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            vendor = Vendor.objects.get(pk=vendor_id, status='active')
        except (Vendor.DoesNotExist, ValueError, TypeError):
            return Response({'vendor_id': 'The selected active vendor was not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = VendorICVSerializer(vendor, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(VendorSerializer(vendor, context=self.get_serializer_context()).data)
    
    @action(detail=False, methods=['get'])
    def get_approvers(self, request):
        from apps.rbac.models import UserProfile
        from apps.hr_core.models import EmployeeMaster
        from django.contrib.auth import get_user_model
        from .services.employee_display import employee_display_names
        User = get_user_model()
        
        role = request.query_params.get('role', '').lower()
        role_title_mapping = {
            'project_manager': ['Project Manager', 'PM', 'Manager - Projects'],
            'engineering_manager': ['Engineering Manager', 'Manager - Engineering', 'Eng Manager'],
            'manager_projects': ['Manager of Projects', 'Manager - Projects', 'Projects Manager'],
            'vp_operations': ['VP Delivery', 'Vice President Delivery', 'VP Operations', 'Vice President Operations', 'VP - Operations', 'Vice President of Operation', 'Project Delivery', 'Operations & Project Delivery'],
            'finance': ['Finance Manager', 'Finance Controller', 'Financial Controller', 'Accountant'],
            'procurement_head': ['Procurement Manager', 'Head of Procurement', 'Procurement Head'],
            'ict_head_admin': ['ICT Administrator', 'ICT Head Admin', 'Head of ICT'],
            'super_admin': ['Super Administrator'],
        }
        assigned_role_mapping = {
            'procurement_head': {
                'codes': [
                    'procurement_manager',
                    'head_of_procurement',
                    'head_procurement',
                    'procurement_head',
                ],
                'names': ['Procurement Manager', 'Head of Procurement', 'Procurement Head'],
            },
            'ict_head_admin': {
                'codes': ['ict_admin', 'ict_head_admin', 'head_of_ict'],
                'names': ['ICT Administrator', 'ICT Head Admin', 'Head of ICT'],
            },
            'super_admin': {
                'codes': ['super_admin', 'superadmin'],
                'names': ['Super Administrator', 'Super Admin'],
            },
        }
        # The general employee directory ranks matching titles without hiding
        # other active users. The PO final-signatory role additionally applies
        # the domain eligibility check below.
        matched_user_ids = set()

        if role and role in role_title_mapping:
            job_titles = role_title_mapping[role]
            matched_qs = UserProfile.objects.filter(
                status='active',
                is_deleted=False,
                job_title__in=job_titles
            ).select_related('user')

            if matched_qs.count() == 0:
                q_objects = Q()
                for title in job_titles:
                    q_objects |= Q(job_title__icontains=title)
                matched_qs = UserProfile.objects.filter(
                    q_objects,
                    status='active',
                    is_deleted=False
                ).select_related('user')

            matched_user_ids = set(matched_qs.values_list('user_id', flat=True))

        matched_by_job_title = len(matched_user_ids) > 0

        profiles = UserProfile.objects.filter(
            status='active', is_deleted=False, user__is_active=True,
        ).select_related('user').distinct()
        if role in assigned_role_mapping:
            assigned_role_q = Q()
            for code in assigned_role_mapping[role]['codes']:
                assigned_role_q |= Q(roles__code__iexact=code)
            for name in assigned_role_mapping[role]['names']:
                assigned_role_q |= Q(roles__name__iexact=name)
            if role == 'super_admin':
                profiles = profiles.filter(
                    Q(user__is_superuser=True)
                    | Q(assigned_role_q, roles__is_active=True)
                ).distinct()
            else:
                profiles = profiles.filter(
                    assigned_role_q,
                    roles__is_active=True,
                ).distinct()
        elif role == 'finance':
            profiles = profiles.filter(
                Q(department__icontains='finance')
                | Q(department__icontains='financial')
                | Q(department__icontains='account')
                | Q(roles__is_active=True, roles__modules__code__istartswith='finance', roles__modules__is_active=True)
                | Q(roles__is_active=True, roles__modules__code__istartswith='invoice', roles__modules__is_active=True)
                | Q(roles__is_active=True, roles__modules__code__istartswith='account', roles__modules__is_active=True)
            ).distinct()
        elif role not in {'any_active', 'po_final_signoff'}:
            profiles = profiles.filter(
                Q(user__is_superuser=True)
                | Q(
                    roles__is_active=True,
                    roles__modules__code='procurement_requisitions',
                    roles__modules__is_active=True,
                )
            ).distinct()

        employee_records = {
            record.user_id: record
            for record in EmployeeMaster.objects.filter(
                user_id__in=profiles.values_list('user_id', flat=True),
            )
        }
        eligible_employment_statuses = {'active', 'probation', 'notice_period'}
        profiles = [
            profile for profile in profiles
            if profile.user_id not in employee_records
            or employee_records[profile.user_id].employment_status in eligible_employment_statuses
        ]
        if role == 'po_final_signoff':
            from .services.approval_eligibility import MODULE_PO, eligible_stage_assignee
            from .services.purchase_order_approvals import MANAGEMENT_STAGE

            profiles = [
                profile for profile in profiles
                if eligible_stage_assignee(profile.user, {'stage': MANAGEMENT_STAGE}, MODULE_PO)
            ]

        profiles = sorted(
            profiles,
            key=lambda p: (
                p.user_id not in matched_user_ids,
                (p.user.first_name or '').lower(),
                (p.user.last_name or '').lower(),
            )
        )

        display_names = employee_display_names(profile.user for profile in profiles)
        users_list = []
        for profile in profiles:
            employee = employee_records.get(profile.user_id)
            users_list.append({
                'id': str(profile.user.id),
                'username': profile.user.get_username(),
                'email': profile.user.email,
                'full_name': display_names[str(profile.user_id)],
                'first_name': profile.user.first_name,
                'last_name': profile.user.last_name,
                'job_title': (
                    employee.designation
                    or employee.job_title_uae
                    or employee.job_title_finland
                    or profile.job_title
                ) if employee else profile.job_title,
                'department': employee.department or profile.department if employee else profile.department,
                'employee_id': employee.employee_number if employee else profile.employee_id,
                'employee_record_id': str(employee.pk) if employee else None,
                'employee_source': 'radai_employee_master' if employee else 'legacy_employee_profile',
                'job_title_match': profile.user_id in matched_user_ids,
                'is_current_user': profile.user_id == request.user.id,
            })
        
        return Response({
            'role': role,
            'count': len(users_list),
            'matched_by_job_title': matched_by_job_title,
            'users': users_list
        })
    
    @action(detail=False, methods=['get'])
    def get_product_services(self, request):
        search_query = request.query_params.get('q', '').strip()
        limit = int(request.query_params.get('limit', 50))
        
        products_qs = PurchaseRequisition.objects.filter(
            product_service__isnull=False
        ).exclude(
            product_service__exact=''
        ).values_list('product_service', flat=True).distinct()
        
        if search_query:
            products_qs = PurchaseRequisition.objects.filter(
                product_service__icontains=search_query
            ).values_list('product_service', flat=True).distinct()
        
        products_list = list(products_qs[:limit])
        
        return Response({
            'count': len(products_list),
            'suggestions': products_list
        })
    @action(detail=False, methods=['get'], url_path='check-pr-number')
    def check_pr_number_endpoint(self, request):
        number = str(request.query_params.get('number', '') or '').strip()
        exclude_id = request.query_params.get('exclude_id')
        queryset = PurchaseRequisition.objects.filter(pr_number__iexact=number)
        if exclude_id:
            queryset = queryset.exclude(pk=exclude_id)
        return Response({
            'number': number,
            'available': bool(number) and not queryset.exists(),
            'message': '' if number and not queryset.exists() else 'This PR number already exists.',
        })
    
    @action(detail=False, methods=['get'])
    def get_projects_departments(self, request):
        """Return project/department suggestions from master data and PR history."""
        search_query = request.query_params.get('q', '').strip()
        limit = int(request.query_params.get('limit', 50))
        
        suggestions = []
        # Source 1: Project master table
        try:
            projects = Project.objects.exclude(
                status__in=['cancelled', 'archived']
            ).select_related('cost_center')
            if search_query:
                projects = projects.filter(
                    Q(project_name__icontains=search_query) |
                    Q(project_number__icontains=search_query) |
                    Q(cost_center__name__icontains=search_query) |
                    Q(cost_center__code__icontains=search_query) |
                    Q(cost_center__department__icontains=search_query)
                )
            
            for project in projects[:limit]:
                department = ''
                if project.cost_center:
                    department = project.cost_center.department or project.cost_center.name
                suggestions.append({
                    'project_id': str(project.id),
                    'value': f"{project.project_name} ({project.project_number})",
                    'label': f"{project.project_number} - {project.project_name}",
                    'project_number': project.project_number,
                    'department': department,
                    'source': 'master'
                })
        except Exception:
            pass
        
        # Source 2: Historical PRs
        pr_projects = PurchaseRequisition.objects.filter(
            project_department__isnull=False
        ).exclude(
            project_department__exact=''
        )
        
        if search_query:
            pr_projects = pr_projects.filter(project_department__icontains=search_query)
        
        pr_projects = pr_projects.values_list('project_department', flat=True).distinct()[:limit]
        
        for project in pr_projects:
            if project not in [s['value'] for s in suggestions]:
                suggestions.append({
                    'value': project,
                    'label': project,
                    'source': 'historical'
                })
        
        return Response({
            'count': len(suggestions),
            'suggestions': suggestions[:limit]
        })
    
    @action(detail=False, methods=['get'])
    def get_ongoing_projects(self, request):
        """Return current projects for the Purchase Recommendation selector."""
        search_query = request.query_params.get('q', '').strip()

        try:
            limit = int(request.query_params.get('limit', 100))
        except (TypeError, ValueError):
            limit = 100
        limit = max(1, min(limit, 500))

        projects = CoreProject.objects.filter(status__in=['planning', 'active'])
        if search_query:
            projects = projects.filter(
                Q(name__icontains=search_query) |
                Q(code__icontains=search_query) |
                Q(client_name__icontains=search_query)
            )

        results = []
        for project in projects.order_by('name')[:limit]:
            custom_fields = (
                project.custom_fields
                if isinstance(project.custom_fields, dict)
                else {}
            )
            department = custom_fields.get('department', '')
            results.append({
                'id': str(project.id),
                'name': project.name,
                'code': project.code,
                'department': department,
                'status': project.status,
                'value': project.name,
                'label': f'{project.code} - {project.name}',
                'project_name': project.name,
                'project_number': project.code,
                'source': 'core_project',
            })

        return Response({
            'count': len(results),
            'projects': results,
        })
    
    @action(detail=False, methods=['get'])
    def get_suppliers(self, request):
        search_query = request.query_params.get('q', '').strip()
        limit = int(request.query_params.get('limit', 50))
        
        suggestions = []
        vendors = Vendor.objects.filter(status='active')
        if search_query:
            vendors = vendors.filter(
                Q(name__icontains=search_query) |
                Q(vendor_code__icontains=search_query) |
                Q(trade_license_number__icontains=search_query) |
                Q(tax_id__icontains=search_query) |
                Q(vat_number__icontains=search_query)
            )
        
        for vendor in vendors[:limit]:
            suggestions.append({
                'vendor_id': str(vendor.id),
                'supplier_name': vendor.name,
                'supplier_business_id': (
                    vendor.trade_license_number
                    or vendor.tax_id
                    or vendor.vat_number
                    or vendor.vendor_code
                ),
                'vendor_code': vendor.vendor_code,
                'rating': vendor.rating,
                'source': 'master'
            })
        
        if len(suggestions) < limit:
            pr_suppliers = PurchaseRequisition.objects.filter(
                supplier_name__isnull=False
            ).exclude(
                supplier_name__exact=''
            )
            
            if search_query:
                pr_suppliers = pr_suppliers.filter(
                    Q(supplier_name__icontains=search_query) |
                    Q(supplier_business_id__icontains=search_query)
                )
            
            pr_suppliers = pr_suppliers.values('supplier_name', 'supplier_business_id').distinct()[:limit]
            
            for supplier in pr_suppliers:
                if supplier['supplier_name'] not in [s['supplier_name'] for s in suggestions]:
                    suggestions.append({
                        'supplier_name': supplier['supplier_name'],
                        'supplier_business_id': supplier['supplier_business_id'],
                        'source': 'historical'
                    })
        
        return Response({
            'count': len(suggestions),
            'suggestions': suggestions[:limit]
        })
    
    @action(detail=False, methods=['get'])
    def get_po_numbers(self, request):
        search_query = request.query_params.get('q', '').strip()
        limit = int(request.query_params.get('limit', 50))
        status_filter = request.query_params.get('status', None)

        suggestions = []
        pos = PurchaseOrder.objects.select_related('vendor').order_by('-created_at')

        if status_filter:
            pos = pos.filter(status=status_filter)
        else:
            # PR references may only select a PO whose lifecycle is complete.
            pos = pos.filter(status='completed')
        
        if search_query:
            pos = pos.filter(
                Q(po_number__icontains=search_query) |
                Q(vendor__name__icontains=search_query) |
                Q(title__icontains=search_query) |
                Q(description__icontains=search_query)
            )

        for po in pos[:limit]:
            suggestions.append({
                'po_number': po.po_number,
                'supplier_name': po.vendor.name,
                'total_amount': str(po.total_amount) if po.total_amount is not None else None,
                'currency': po.currency,
                'status': po.status,
            })
        
        return Response({
            'count': len(suggestions),
            'suggestions': suggestions
        })
    def _record_rejection_referral(self, request, target, remarks):
        from django.db import transaction

        with transaction.atomic():
            observed = self.get_object()
            pr = PurchaseRequisition.objects.select_for_update().get(pk=observed.pk)
            self._enforce_team_mutation(pr)
            RequisitionWorkflowService._check_decision_precondition(
                pr, request.data.get('expected_updated_at', empty),
            )
            if canonicalize_pr_status(pr.status) != 'rejected':
                raise ValidationError({'error': 'Only rejected recommendations can be referred.'})
            target = str(target or '').strip().lower()
            if target not in {'moe', 'mop'}:
                raise ValidationError({'target': 'Select MoE or MoP.'})
            remarks = str(remarks or '').strip()
            if len(remarks) < 10:
                raise ValidationError({'remarks': 'Add at least 10 characters explaining the discussion required.'})
            pr.resolution_referral = {
                'target': target,
                'target_label': 'Manager of Engineering' if target == 'moe' else 'Manager of Projects',
                'remarks': remarks[:2000],
                'referred_by_id': str(request.user.id),
                'referred_by_name': request.user.get_full_name() or request.user.email,
                'referred_at': timezone.now().isoformat(),
                'status': 'open',
            }
            pr.save(update_fields=['resolution_referral', 'updated_at'])
            return pr

    @action(detail=True, methods=['post'], url_path='refer-rejection')
    def refer_rejection(self, request, pk=None):
        pr = self._record_rejection_referral(request, request.data.get('target'), request.data.get('remarks'))
        return Response(self._build_requisition_response(pr))

    @action(detail=False, methods=['get'], url_path='check_po_conflict')
    def check_po_conflict(self, request):
        po_number = request.query_params.get('po_number', '').strip()
        pr_id = request.query_params.get('pr_id', '').strip()
        
        if not po_number:
            return Response({
                'conflict': False,
                'message': 'No PO number provided'
            })
        
        conflicting_prs = PurchaseRequisition.objects.filter(
            po_manually_entered=po_number
        )
        
        if pr_id:
            conflicting_prs = conflicting_prs.exclude(pk=pr_id)
        
        if conflicting_prs.exists():
            first_conflict = conflicting_prs.first()
            return Response({
                'conflict': True,
                'existing_pr': first_conflict.pr_number,
                'message': f'PO number "{po_number}" is already used in PR #{first_conflict.pr_number}'
            })
        
        return Response({
            'conflict': False,
            'message': 'PO number is available'
        })
    
    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        """Archive the rejected round and open a draft for explicit resubmission."""
        from .services.requisition_revisions import reopen_requisition

        observed = self.get_object()
        pr = reopen_requisition(observed.pk, request, request.data.get('expected_updated_at', empty))
        return Response(self._build_requisition_response(pr))

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        """Cancel an eligible recommendation and retain the complete audit history."""
        if set(request.data) - {'reason', 'expected_updated_at'}:
            raise ValidationError({'error': 'Cancellation accepts only a reason and the saved timestamp.'})
        pr = RequisitionWorkflowService.cancel(
            pk,
            request.user,
            request.data.get('reason', ''),
            request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """Explicitly start approval after a saved draft has been confirmed."""
        from django.db import transaction
        from rest_framework.fields import empty
        from .services.requisition_concurrency import check_requisition_precondition

        with transaction.atomic():
            observed = self.get_object()
            pr = PurchaseRequisition.objects.select_for_update().get(pk=observed.pk)
            self._enforce_team_mutation(pr)
            check_requisition_precondition(pr, request.data.get('expected_updated_at', empty))
            workflow = request.data.get('approval_workflow_config')
            if workflow is not None and canonicalize_pr_status(pr.status) == 'draft':
                serializer = self.get_serializer(
                    pr,
                    data={'approval_workflow_config': workflow, 'expected_updated_at': pr.updated_at},
                    partial=True,
                )
                serializer.is_valid(raise_exception=True)
                serializer.save()
            pr = RequisitionWorkflowService.submit(pk, request.user)
            return Response(self._build_requisition_response(pr))

    @action(detail=True, methods=['post'])
    def convert_to_po(self, request, pk=None):
        pr, po = RequisitionConversionService.convert(pk, request.user)
        return Response({
            'message': f'Requisition converted to purchase order {po.po_number}.',
            'requisition': self._build_requisition_response(pr),
            'purchase_order': PurchaseOrderSerializer(po, context=self.get_serializer_context()).data,
        }, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='link-purchase-order')
    def link_purchase_order(self, request, pk=None):
        """Link an existing PO after an explicit procurement user selection."""
        from uuid import UUID
        from .services.pr_document_reconciliation import link_selected_purchase_order

        raw_id = request.data.get('purchase_order_id')
        try:
            purchase_order_id = UUID(str(raw_id))
        except (ValueError, TypeError, AttributeError):
            return Response({'error': 'Select a valid purchase order.'}, status=status.HTTP_400_BAD_REQUEST)
        pr = self.get_object()
        po_link = link_selected_purchase_order(pr, purchase_order_id, actor=request.user)
        response_status = status.HTTP_200_OK
        payload = {'requisition_id': str(pr.pk), 'po_link': po_link}
        if po_link['manual_link_required']:
            payload['error'] = po_link['message']
            response_status = status.HTTP_404_NOT_FOUND if po_link['status'] == 'not_found' else status.HTTP_409_CONFLICT
        return Response(payload, status=response_status)
    
    @action(detail=True, methods=['post'])
    def upload_attachment(self, request, pk=None):
        pr = self.get_object()
        self._enforce_team_mutation(pr)
        files = request.FILES.getlist('files', [])
        
        if not files:
            return Response(
                {'error': 'No files provided'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        serializer = self.get_serializer(pr)
        uploaded = serializer._upload_attachments(pr, files)
        
        return Response({
            'message': f'{len(uploaded)} file(s) uploaded successfully',
            'attachments': pr.attachments
        })

    @action(detail=True, methods=['get'], url_path='export-word')
    def export_word(self, request, pk=None):
        """Download saved PR data without changing its lifecycle or evidence."""
        pr = self.get_object()
        content = build_purchase_requisition_docx(self.get_serializer(pr).data)
        filename = build_procurement_pdf_filename(pr.pr_number, 'pr', pr.issued_date)[:-4] + '.docx'
        response = HttpResponse(content, content_type=DOCX_MIME_TYPE)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=True, methods=['get'])
    def export_pdf(self, request, pk=None):
        pr = self.get_object()

        if canonicalize_pr_status(pr.status) not in {'approved', 'converted'}:
            return Response(
                {'error': 'Only approved or converted requisitions can be exported as PDF.'},
                status=status.HTTP_400_BAD_REQUEST
            )

        filename = build_procurement_pdf_filename(
            pr.pr_number or pr.id,
            'pr',
            pr.issued_date or timezone.localdate(),
        )

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'

        buffer = io.BytesIO()
        doc = SimpleDocTemplate(
            buffer,
            pagesize=letter,
            rightMargin=36,
            leftMargin=36,
            topMargin=36,
            bottomMargin=36,
        )

        story = []
        styles = getSampleStyleSheet()

        PRIMARY_BLUE = colors.HexColor('#2563EB')
        SLATE_DARK = colors.HexColor('#0F172A')
        TEXT_MUTED = colors.HexColor('#64748B')
        BG_LIGHT = colors.HexColor('#F8FAFC')
        BORDER_COLOR = colors.HexColor('#E2E8F0')
        APPROVED_GREEN = colors.HexColor('#16A34A')

        style_company = ParagraphStyle('CompanyTitle', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=18, leading=22, textColor=PRIMARY_BLUE)
        style_doc_title = ParagraphStyle('DocTitle', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=14, leading=18, textColor=SLATE_DARK, alignment=2)
        style_badge = ParagraphStyle('Badge', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=10, leading=12, textColor=APPROVED_GREEN, alignment=2)
        style_label = ParagraphStyle('Label', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=TEXT_MUTED)
        style_value = ParagraphStyle('Value', parent=styles['Normal'], fontName='Helvetica', fontSize=9, leading=12, textColor=SLATE_DARK)
        style_table_header = ParagraphStyle('TableHeader', parent=styles['Normal'], fontName='Helvetica-Bold', fontSize=8, leading=10, textColor=colors.white)
        style_table_cell = ParagraphStyle('TableCell', parent=styles['Normal'], fontName='Helvetica', fontSize=8, leading=11, textColor=SLATE_DARK)

        # Header section with the controlled RADAI logo mark.
        brand_identity = Table(
            [[
                RADAILogoMark(42),
                Paragraph(
                    '<b>RADAI PROCUREMENT</b><br/>'
                    '<font size="8" color="#64748B">Oil &amp; Gas Standard Compliance</font>',
                    style_company,
                ),
            ]],
            colWidths=[0.68 * inch, 2.57 * inch],
        )
        brand_identity.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (0, 0), 8),
            ('RIGHTPADDING', (1, 0), (1, 0), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        header_data = [
            [
                brand_identity,
                [
                    Paragraph('<b>PURCHASE REQUISITION</b>', style_doc_title),
                    Paragraph('STATUS: <b>APPROVED</b>', style_badge),
                ],
            ]
        ]
        header_table = Table(header_data, colWidths=[3.25 * inch, 4.25 * inch])
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ]))
        story.append(header_table)
        story.append(Spacer(1, 10))
        story.append(HRFlowable(width='100%', thickness=1.5, color=PRIMARY_BLUE, spaceBefore=0, spaceAfter=12))

        requester_name = pr.issued_by.get_full_name() if pr.issued_by else 'N/A'
        project_reference = pr.project or pr.project_department or 'N/A'
        department_name = pr.department or pr.project_department or 'N/A'

        meta_data = [
            [
                Paragraph('REQUISITION DETAILS', style_label),
                Paragraph('PROJECT &amp; VENDOR INFO', style_label),
            ],
            [
                Paragraph(
                    f'<b>PR Number:</b> {pr.pr_number or "N/A"}{" (PT)" if getattr(pr, "pass_through", False) else ""}<br/>'
                    f'<b>Date Issued:</b> {pr.issued_date or "N/A"}<br/>'
                    f'<b>Issued By:</b> {requester_name}<br/>'
                    f'<b>Department:</b> {department_name}',
                    style_value,
                ),
                Paragraph(
                    f'<b>Project Reference:</b> {project_reference}<br/>'
                    f'<b>Supplier/Vendor:</b> {pr.supplier_name or "RAD Internal"}<br/>'
                    f'<b>Business ID / License:</b> {pr.supplier_business_id or "N/A"}',
                    style_value,
                ),
            ],
        ]
        meta_table = Table(meta_data, colWidths=[3.75 * inch, 3.75 * inch])
        meta_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), BG_LIGHT),
            ('BOX', (0, 0), (-1, -1), 1, BORDER_COLOR),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, BORDER_COLOR),
            ('PADDING', (0, 0), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(meta_table)
        story.append(Spacer(1, 14))

        items_data = [[
            Paragraph('Item', style_table_header),
            Paragraph('Description', style_table_header),
            Paragraph('API / ASME Standard', style_table_header),
            Paragraph('Qty', style_table_header),
            Paragraph('UOM', style_table_header),
            Paragraph('Unit Price', style_table_header),
            Paragraph('Discount', style_table_header),
            Paragraph('Line Total', style_table_header),
        ]]

        raw_items = pr.items if isinstance(pr.items, list) else []

        if not raw_items and pr.product_service:
            raw_items = [{
                'description': pr.product_service,
                'tag': 'Standard',
                'qty': 1,
                'uom': 'LOT',
                'unit_price': float(pr.total_price or 0),
                'discount': 0,
                'total': float(pr.total_price or 0),
            }]

        def _to_float(value, default=0.0):
            try:
                return float(value)
            except (TypeError, ValueError):
                return default

        normalized_items = []
        for item in raw_items:
            description = item.get('description') or item.get('desc') or item.get('item') or 'N/A'
            standards = item.get('tag') or item.get('standard') or item.get('standards') or item.get('api_asme_standard')
            if isinstance(standards, list):
                standards = ', '.join([str(s) for s in standards if s])
            standards = standards or 'Standard'

            qty = _to_float(item.get('quantity', item.get('qty')), None)
            uom = item.get('uom') or item.get('unit_of_measure') or item.get('unit') or 'EA'
            unit_price = _to_float(item.get('unit_price', item.get('price')), None)
            discount = _to_float(item.get('discount', item.get('line_discount', 0)), 0)
            calculated_total = (qty * unit_price) - discount if qty is not None and unit_price is not None else None
            line_total = _to_float(item.get('line_total', item.get('total')), calculated_total)

            normalized_items.append({
                'description': description,
                'standards': standards,
                'qty': qty,
                'uom': uom,
                'unit_price': unit_price,
                'discount': discount,
                'line_total': line_total,
            })

        for idx, item in enumerate(normalized_items, start=1):
            items_data.append([
                Paragraph(str(idx), style_table_cell),
                Paragraph(item['description'], style_table_cell),
                Paragraph(f"<font color='#2563EB'><b>{item['standards']}</b></font>", style_table_cell),
                Paragraph(f"{item['qty']:,.2f}".rstrip('0').rstrip('.') if item['qty'] is not None else '', style_table_cell),
                Paragraph(str(item['uom']), style_table_cell),
                Paragraph(f"{item['unit_price']:,.2f}" if item['unit_price'] is not None else '', style_table_cell),
                Paragraph(f"{item['discount']:,.2f}", style_table_cell),
                Paragraph(f"<b>{item['line_total']:,.2f}</b>" if item['line_total'] is not None else '', style_table_cell),
            ])

        items_table = Table(items_data, colWidths=[0.35 * inch, 2.15 * inch, 1.6 * inch, 0.5 * inch, 0.5 * inch, 0.85 * inch, 0.8 * inch, 0.9 * inch])
        items_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), PRIMARY_BLUE),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (3, 1), (-1, -1), 'RIGHT'),
            ('GRID', (0, 0), (-1, -1), 0.5, BORDER_COLOR),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, BG_LIGHT]),
            ('LEFTPADDING', (0, 0), (-1, -1), 5),
            ('RIGHTPADDING', (0, 0), (-1, -1), 5),
            ('TOPPADDING', (0, 0), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 5),
        ]))
        story.append(items_table)
        story.append(Spacer(1, 12))

        subtotal = _to_float(pr.net_total_excl_vat, sum(item['line_total'] or 0 for item in normalized_items))
        vat_value = _to_float(pr.total_price, subtotal) - _to_float(pr.net_total_excl_vat, subtotal)
        grand_total = _to_float(pr.total_price, subtotal + vat_value)
        currency = pr.currency or 'AED'

        totals_data = [
            [Paragraph('Subtotal (excl. VAT):', style_label), Paragraph(f"{subtotal:,.2f} {currency}", style_value)],
            [Paragraph('VAT:', style_label), Paragraph(f"{vat_value:,.2f} {currency}", style_value)],
            [Paragraph('<b>Grand Total:</b>', style_label), Paragraph(f"<b>{grand_total:,.2f} {currency}</b>", style_value)],
        ]
        totals_table = Table(totals_data, colWidths=[2.0 * inch, 1.5 * inch])
        totals_table.setStyle(TableStyle([
            ('ALIGN', (0, 0), (-1, -1), 'RIGHT'),
            ('LINEABOVE', (0, 2), (-1, 2), 1, PRIMARY_BLUE),
            ('PADDING', (0, 0), (-1, -1), 4),
        ]))

        story.append(Table([["", totals_table]], colWidths=[3.9 * inch, 3.6 * inch]))
        story.append(Spacer(1, 12))

        from html import escape
        from .services.requisition_word_export import applicable_single_source_justification
        justification = applicable_single_source_justification(
            getattr(pr, 'single_source_justification', ''), getattr(pr, 'selected_vendors', None),
            getattr(pr, 'price_remarks_data', None),
        )
        if justification:
            justification_table = Table([
                [Paragraph('SINGLE SOURCE JUSTIFICATION', style_label)],
                [Paragraph(escape(justification).replace('\n', '<br/>'), style_value)],
            ], colWidths=[7.5 * inch])
            justification_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, -1), BG_LIGHT),
                ('BOX', (0, 0), (-1, -1), 1, BORDER_COLOR),
                ('PADDING', (0, 0), (-1, -1), 8),
            ]))
            story.append(justification_table)
            story.append(Spacer(1, 12))

        pm_name = pr.pm_name.get_full_name() if pr.pm_name else 'N/A'
        vp_name = pr.vp_op_name.get_full_name() if pr.vp_op_name else 'N/A'
        pm_date = pr.pm_approved_at.strftime('%Y-%m-%d %H:%M UTC') if pr.pm_approved_at else 'N/A'
        vp_date = pr.vp_op_approved_at.strftime('%Y-%m-%d %H:%M UTC') if pr.vp_op_approved_at else 'N/A'

        approval_data = [
            [
                Paragraph('<b>PROJECT MANAGER SIGN-OFF</b>', style_label),
                Paragraph('<b>EXECUTIVE / VP SIGN-OFF</b>', style_label),
            ],
            [
                Paragraph(
                    f'<b>Approver:</b> {pm_name}<br/>'
                    f'<b>Status:</b> <font color="#16A34A"><b>{pr.pm_approval_status.upper()}</b></font><br/>'
                    f'<b>Date:</b> {pm_date}<br/>'
                    f'<i>Comments: Technical and standards verification completed.</i>',
                    style_value,
                ),
                Paragraph(
                    f'<b>Approver:</b> {vp_name}<br/>'
                    f'<b>Status:</b> <font color="#16A34A"><b>{pr.vp_op_approval_status.upper()}</b></font><br/>'
                    f'<b>Date:</b> {vp_date}<br/>'
                    f'<i>Comments: Commercial terms and budget approved.</i>',
                    style_value,
                ),
            ],
        ]
        approval_table = Table(approval_data, colWidths=[3.75 * inch, 3.75 * inch])
        approval_table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, -1), colors.HexColor('#F1F5F9')),
            ('BOX', (0, 0), (-1, -1), 1, BORDER_COLOR),
            ('INNERGRID', (0, 0), (-1, -1), 0.5, BORDER_COLOR),
            ('PADDING', (0, 0), (-1, -1), 8),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
        ]))
        story.append(approval_table)

        from .services.requisition_pdf_layout import build_single_page_requisition
        build_single_page_requisition(doc, story)
        buffer.seek(0)
        response.write(buffer.read())
        return response
    
    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        """Return counts for the canonical PR lifecycle."""
        queryset = self.get_queryset()

        totals = {
            lifecycle_status: queryset.filter(
                status__in=stored_values_for(lifecycle_status)
            ).count()
            for lifecycle_status in (
                'draft', 'submitted', 'in_review', 'approved',
                'rejected', 'cancelled', 'converted',
            )
        }
        totals['total'] = queryset.count()
        totals['pending'] = totals['submitted'] + totals['in_review']
        
        by_priority = queryset.values('priority').annotate(
            count=Count('id')
        )
        
        recent = queryset[:10]
        recent_serializer = self.get_serializer(recent, many=True)
        
        return Response({
            'totals': {
                **totals,
            },
            'by_priority': list(by_priority),
            'recent': recent_serializer.data
        })
    
    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        pr = RequisitionWorkflowService.approve(
            pk,
            request.user,
            require_signature=True,
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    
    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        pr = RequisitionWorkflowService.reject(
            pk,
            request.user,
            request.data.get('reason', ''),
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response(self._build_requisition_response(pr))
    @action(detail=False, methods=['get'], url_path='export-to-excel')
    def export_to_excel(self, request):
        import io
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from django.http import HttpResponse
        
        queryset = self.get_queryset()
        
        wb = Workbook()
        ws = wb.active
        ws.title = "Purchase Requisitions"
        
        headers = [
            'PR No.', 'PO Number', 'Description', 'Project Details',
            'Supplier Name', 'PR Value', 'Currency', 'Approval Status',
            'Priority', 'Created Date', 'Required Date'
        ]
        
        header_fill = PatternFill(start_color='366092', end_color='366092', fill_type='solid')
        header_font = Font(bold=True, color='FFFFFF')
        
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=1, column=col_num)
            cell.value = header
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal='center', vertical='center')
        
        for row_num, pr in enumerate(queryset, 2):
            approval_status = pr.get_detailed_approval_status()
            
            ws.cell(row=row_num, column=1, value=pr.pr_number)
            ws.cell(row=row_num, column=2, value=pr.po_manually_entered or pr.po_number_reference or 'N/A')
            ws.cell(row=row_num, column=3, value=pr.product_service or plain_text(pr.description_reason))
            ws.cell(row=row_num, column=4, value=pr.project_department or pr.project)
            ws.cell(row=row_num, column=5, value=pr.supplier_name or 'N/A')
            ws.cell(row=row_num, column=6, value=float(pr.total_price) if pr.total_price else 0)
            ws.cell(row=row_num, column=7, value=pr.currency)
            ws.cell(row=row_num, column=8, value=approval_status['display'])
            ws.cell(row=row_num, column=9, value=pr.get_priority_display())
            ws.cell(row=row_num, column=10, value=pr.created_at.strftime('%Y-%m-%d') if pr.created_at else '')
            ws.cell(row=row_num, column=11, value=pr.required_date.strftime('%Y-%m-%d') if pr.required_date else '')
        
        for column in ws.columns:
            max_length = 0
            column_letter = column[0].column_letter
            for cell in column:
                try:
                    if len(str(cell.value)) > max_length:
                        max_length = len(str(cell.value))
                except:
                    pass
            adjusted_width = min(max_length + 2, 50)
            ws.column_dimensions[column_letter].width = adjusted_width
        
        output = io.BytesIO()
        wb.save(output)
        output.seek(0)
        
        response = HttpResponse(
            output.read(),
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = 'attachment; filename=purchase_requisitions.xlsx'
        
        return response
    
    @action(detail=False, methods=['get'], url_path='pending-approvals-dashboard')
    def pending_approvals_dashboard(self, request):
        pending_prs = self.get_queryset().filter(
            status__in=['submitted', 'pm_approved', 'vp_approved']
        )
        
        dashboard_data = {
            'total_pending': pending_prs.count(),
            'under_review': [],
            'overdue': [],
            'by_level': {},
            'by_priority': {},
            'by_department': {},
            'recent_rejections': [],
            'escalated_rejections': []
        }
        
        for pr in pending_prs:
            detailed_status = pr.get_detailed_approval_status()
            
            pr_data = {
                'id': str(pr.id),
                'pr_number': pr.pr_number,
                'po_number': pr.po_manually_entered or pr.po_number_reference or 'N/A',
                'description': pr.product_service or plain_text(pr.description_reason),
                'project': pr.project_department or pr.project,
                'supplier': pr.supplier_name,
                'value': float(pr.total_price) if pr.total_price else 0,
                'currency': pr.currency,
                'priority': pr.priority,
                'status': detailed_status['status'],
                'status_display': detailed_status['display'],
                'is_overdue': detailed_status.get('is_overdue', False),
                'days_pending': detailed_status.get('days_pending', 0),
                'current_level': pr.current_approval_level,
                'created_at': pr.created_at.isoformat() if pr.created_at else None
            }
            
            if detailed_status.get('is_overdue'):
                dashboard_data['overdue'].append(pr_data)
            else:
                dashboard_data['under_review'].append(pr_data)
            
            level_key = f"Level {pr.current_approval_level}"
            dashboard_data['by_level'][level_key] = dashboard_data['by_level'].get(level_key, 0) + 1
            dashboard_data['by_priority'][pr.priority] = dashboard_data['by_priority'].get(pr.priority, 0) + 1
            
            dept = pr.department or 'Unknown'
            dashboard_data['by_department'][dept] = dashboard_data['by_department'].get(dept, 0) + 1
        
        recent_rejections = self.get_queryset().filter(status='rejected').order_by('-updated_at')[:10]
        dashboard_data['recent_rejections'] = [
            {
                'id': str(pr.id),
                'pr_number': pr.pr_number,
                'description': pr.product_service or plain_text(pr.description_reason),
                'rejection_reason': pr.rejection_reason,
                'rejected_at': pr.updated_at.isoformat() if pr.updated_at else None,
                'escalated': pr.rejection_escalated_to_moe or pr.rejection_escalated_to_mop
            }
            for pr in recent_rejections
        ]
        
        escalated = self.get_queryset().filter(
            Q(rejection_escalated_to_moe=True) | Q(rejection_escalated_to_mop=True)
        ).order_by('-escalation_initiated_at')
        dashboard_data['escalated_rejections'] = [
            {
                'id': str(pr.id),
                'pr_number': pr.pr_number,
                'description': pr.product_service or plain_text(pr.description_reason),
                'escalated_to': 'MoE' if pr.rejection_escalated_to_moe else 'MoP',
                'escalation_notes': pr.escalation_notes,
                'resolved': pr.escalation_resolved,
                'escalated_at': pr.escalation_initiated_at.isoformat() if pr.escalation_initiated_at else None
            }
            for pr in escalated
        ]
        
        dashboard_data['summary'] = {
            'total_pending': dashboard_data['total_pending'],
            'under_review_count': len(dashboard_data['under_review']),
            'overdue_count': len(dashboard_data['overdue']),
            'urgent_count': dashboard_data['by_priority'].get('urgent', 0),
            'escalated_count': len(dashboard_data['escalated_rejections'])
        }
        
        return Response(dashboard_data)
    
    @action(detail=True, methods=['post'], url_path='escalate-rejection')
    def escalate_rejection(self, request, pk=None):
        # Legacy callers share the real referral command instead of saving an
        # unlocked, stale requisition with attributes that are not model fields.
        pr = self._record_rejection_referral(
            request, request.data.get('escalate_to'), request.data.get('escalation_notes'),
        )
        return Response({
            'message': f'PR escalated to {pr.resolution_referral["target"].upper()} successfully',
            'data': self.get_serializer(pr).data,
        })


class PurchaseOrderViewSet(viewsets.ModelViewSet):
    business_approval_actions = {'approve', 'reject'}
    queryset = PurchaseOrder.objects.all().select_related(
        'vendor', 'pr_reference', 'project', 'enterprise_project',
        'created_by', 'approved_by', 'budget_allocation',
    ).prefetch_related('receipts').order_by('-created_at', '-id')
    serializer_class = PurchaseOrderSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement_orders'
    pagination_class = VendorPagination
    parser_classes = [FormParser, MultiPartParser, JSONParser]

    @action(detail=True, methods=['post'], url_path='correct-number')
    def correct_number(self, request, pk=None):
        from .services.purchase_order_number_correction import correct_purchase_order_number

        order = correct_purchase_order_number(self.get_object(), request)
        return Response(self.get_serializer(order).data)

    def destroy(self, request, *args, **kwargs):
        from .services.procurement_lifecycle import delete_order

        delete_order(self.get_object().pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def create(self, request, *args, **kwargs):
        """Create a PO and pass repeated multipart attachment fields intact."""
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        files = request.FILES.getlist('attachments_files', [])
        serializer.save(**({'attachments_files': files} if files else {}))
        headers = self.get_success_headers(serializer.data)
        return Response(serializer.data, status=status.HTTP_201_CREATED, headers=headers)

    def update(self, request, *args, **kwargs):
        """Update a PO with optional files from its dedicated Attachments tab."""
        partial = kwargs.pop('partial', False)
        instance = self.get_object()
        serializer = self.get_serializer(instance, data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        files = request.FILES.getlist('attachments_files', [])
        serializer.save(**({'attachments_files': files} if files else {}))
        return Response(serializer.data)

    def get_permissions(self):
        # Any active employee may be selected as a PO approver. Assignment is
        # enforced inside the approval actions, so procurement module access is
        # not required merely to view or action that employee's own queue.
        # Similarly, users with procurement_requisitions access should be able
        # to create and update purchase orders (often converted from PRs).
        # Helper actions like available-requisitions, available-projects, and
        # create-project are also needed during PO creation.
        if self.action in {
            'pending_for_me', 'approve', 'reject', 'retrieve',
            'create', 'update', 'partial_update',
            'available_requisitions', 'available_projects', 'create_project',
            'reserve_number',
            'preview_document',
            'uploaded_documents', 'uploaded_document_content',
        }:
            return [IsAuthenticated()]
        return super().get_permissions()

    def retrieve(self, request, *args, **kwargs):
        order = self.get_object()
        self._check_order_read_access(request, order)
        return Response(self.get_serializer(order).data)

    def _check_order_read_access(self, request, order):
        """Apply the same requester/approver rules to order data and originals."""
        has_module = HasModuleAccess().has_permission(request, self)
        is_owner = order.created_by_id == request.user.id
        is_assigned = any(
            _entry_matches_user(entry, request.user)
            for entry in (order.approval_log or [])
        )
        if not (has_module or is_owner or is_assigned):
            raise PermissionDenied('You are not assigned to this Purchase Order.')

    @action(detail=True, methods=['get'], url_path='uploaded-documents')
    def uploaded_documents(self, request, pk=None):
        """List originals attached to this saved PO, without storage URLs."""
        from .services.purchase_order_sources import uploaded_purchase_order_sources

        order = self.get_object()
        self._check_order_read_access(request, order)
        results = []
        for source in uploaded_purchase_order_sources(order):
            results.append({
                'id': source['id'],
                'filename': source['filename'],
                'uploaded_at': source['uploaded_at'],
                'content_url': self.reverse_action(
                    'uploaded-document-content', kwargs={'pk': order.pk, 'document_id': source['id']},
                    request=None,
                ),
            })
        return Response({'count': len(results), 'results': results})

    @action(detail=True, methods=['get'], url_path=r'uploaded-documents/(?P<document_id>[^/.]+)/content')
    def uploaded_document_content(self, request, pk=None, document_id=None):
        """Stream original bytes only after checking both order and source link."""
        from django.core.files.storage import default_storage
        from django.http import FileResponse
        from .services.purchase_order_sources import uploaded_purchase_order_sources

        order = self.get_object()
        self._check_order_read_access(request, order)
        source = next((item for item in uploaded_purchase_order_sources(order) if item['id'] == document_id), None)
        if not source or not source['storage_key']:
            return Response({'error': 'The uploaded PO PDF is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            stored_file = default_storage.open(source['storage_key'], 'rb')
        except FileNotFoundError:
            return Response({'error': 'The uploaded PO PDF is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            return Response({'error': 'The uploaded PO PDF could not be loaded. Please retry.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        response = FileResponse(stored_file, content_type='application/pdf', as_attachment=False, filename=source['filename'])
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response
    
    def get_queryset(self):
        queryset = super().get_queryset()
        
        status_filter = self.request.query_params.get('status', None)
        if status_filter:
            queryset = queryset.filter(status=status_filter)
        
        vendor_id = self.request.query_params.get('vendor', None)
        if vendor_id:
            queryset = queryset.filter(vendor_id=vendor_id)

        # Canonical cross-department project filter. Legacy procurement project
        # IDs remain accepted only as an explicit compatibility parameter.
        enterprise_project_id = self.request.query_params.get('enterprise_project', None)
        if enterprise_project_id:
            queryset = queryset.filter(enterprise_project_id=enterprise_project_id)
        legacy_project_id = self.request.query_params.get('legacy_project', None)
        if legacy_project_id:
            queryset = queryset.filter(project_id=legacy_project_id)
        
        search = self.request.query_params.get('search', None)
        if search:
            queryset = queryset.filter(
                Q(po_number__icontains=search) |
                Q(title__icontains=search) |
                Q(vendor__name__icontains=search)
            )
        
        return queryset.order_by('-created_at', '-id')

    @action(detail=False, methods=['get'], url_path='pending-for-me')
    def pending_for_me(self, request):
        queue = pending_entries_for(
            request.user,
            self.get_queryset().select_related('created_by'),
        )
        if str(request.query_params.get('count_only') or '').lower() == 'true':
            return Response({'count': len(queue), 'pending_count': len(queue), 'results': []})

        results = []
        for order, index, entry in queue[:100]:
            payload = self.get_serializer(order).data
            payload.update({
                'approval_queue_id': f'{order.id}:{index}',
                'approval_stage': entry.get('stage'),
                'approval_status': entry.get('status'),
                'approval_level': entry.get('level', index),
                'approver_name': entry.get('approver'),
            })
            results.append(payload)
        return Response({'count': len(queue), 'pending_count': len(queue), 'results': results})

    def _record_approval_decision(self, request, decision):
        order = self.get_object()
        note = request.data.get('note') or request.data.get('reason') or ''
        stage = request.data.get('approval_stage') or ''
        updated, entry = record_decision(
            order, request.user, decision, stage=stage, comment=note,
            require_signature=decision == 'approve',
            expected_updated_at=request.data.get('expected_updated_at', empty),
        )
        return Response({
            'message': f"{entry['stage']} {entry['status'].lower()} successfully.",
            'approval': entry,
            'purchase_order': self.get_serializer(updated).data,
        })

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return self._record_approval_decision(request, 'approve')

    @action(detail=True, methods=['post'])
    def reject(self, request, pk=None):
        return self._record_approval_decision(request, 'reject')

    @action(detail=True, methods=['post'])
    def reopen(self, request, pk=None):
        """Archive the rejected round and open the order for correction."""
        from .services.purchase_order_revisions import reopen_purchase_order

        order = reopen_purchase_order(self.get_object(), request, request.data.get('expected_updated_at', empty))
        return Response(self.get_serializer(order).data)

    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        """Send a reopened order back to its assigned approvers."""
        from .services.purchase_order_revisions import resubmit_purchase_order

        order = resubmit_purchase_order(self.get_object(), request, request.data.get('expected_updated_at', empty))
        return Response(self.get_serializer(order).data)

    @action(detail=False, methods=['post'], url_path='preview-document')
    def preview_document(self, request):
        """Preview/export current editor content without saving or uploading it."""
        from django.core.exceptions import ValidationError as ModelValidationError
        from rest_framework.exceptions import ValidationError, NotFound
        from apps.rbac.action_policy import request_action_allowed, record_workflow_not_denied
        from .services.purchase_order_document_preview import document_preview_order

        order_id = request.data.get('order_id')
        required_action = 'update' if order_id else 'create'
        if not (record_workflow_not_denied(request.user, 'procurement_orders', 'read')
                and request_action_allowed(request, 'procurement_orders', required_action)):
            raise PermissionDenied('Purchase order edit access is required to preview editor changes.')
        base = None
        if order_id:
            try:
                base = self.get_queryset().get(pk=order_id)
            except (PurchaseOrder.DoesNotExist, ModelValidationError, TypeError, ValueError) as exc:
                raise NotFound('Purchase order not found.') from exc
            self._check_order_read_access(request, base)
        output_format = request.data.get('format', 'pdf')
        if output_format not in {'pdf', 'word'}:
            raise ValidationError({'format': 'Select PDF or Word.'})
        order = document_preview_order(
            request.data.get('snapshot'), base=base,
            attachment_metadata=request.data.get('attachment_metadata'),
            uploads=request.FILES.getlist('attachments'),
        )
        filename = build_procurement_pdf_filename(order.po_number or 'Purchase-Order-Draft', 'po', order.po_date)
        warnings = []
        try:
            if output_format == 'word':
                content, warnings = build_purchase_order_docx(order, with_warnings=True)
                content_type = 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
                filename = filename[:-4] + '.docx'
            else:
                content, warnings = build_purchase_order_pdf(order)
                content_type = 'application/pdf'
        except ValueError as exc:
            raise ValidationError({'description': 'This narrative layout could not be rendered. Simplify deeply nested content or unusually wide tables.'}) from exc
        response = HttpResponse(content, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'no-store'
        if warnings:
            response['X-PO-Attachment-Warnings'] = str(len(warnings))
        return response

    @action(detail=True, methods=['get'], url_path='export-pdf')
    def export_pdf(self, request, pk=None):
        """Export the PO and merge supporting documents in attachment order."""
        order = self.get_object()
        content, warnings = build_purchase_order_pdf(order)
        filename = build_procurement_pdf_filename(order.po_number, 'po', order.po_date)
        response = HttpResponse(content, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        if warnings:
            response['X-PO-Attachment-Warnings'] = str(len(warnings))
        return response

    @action(detail=True, methods=['get'], url_path='export-word')
    def export_word(self, request, pk=None):
        """Export the editable company PO with the PDF's supporting pages."""
        order = self.get_object()
        content, warnings = build_purchase_order_docx(order, with_warnings=True)
        pdf_name = build_procurement_pdf_filename(order.po_number, 'po', order.po_date)
        filename = pdf_name[:-4] + '.docx'
        response = HttpResponse(
            content,
            content_type='application/vnd.openxmlformats-officedocument.wordprocessingml.document',
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Cache-Control'] = 'no-store'
        if warnings:
            response['X-PO-Attachment-Warnings'] = str(len(warnings))
        return response

    @action(detail=False, methods=['get'], url_path='available-requisitions')
    def available_requisitions(self, request):
        """Existing PRs available for Purchase Order linkage and search."""
        queryset = PurchaseRequisition.objects.select_related(
            'issued_by', 'requested_by', 'vendor'
        ).only(
            'id', 'pr_number', 'status', 'supplier_name', 'vendor_id', 'vendor__name',
            'project_department', 'product_service', 'title', 'total_price', 'net_total_excl_vat',
            'estimated_budget', 'price_remarks_data', 'currency', 'description_reason', 'category', 'required_date',
            'items', 'purchase_recommendation', 'project_details', 'project', 'enterprise_project_id', 'created_at',
            'issued_by__first_name', 'issued_by__last_name', 'issued_by__email',
            'requested_by__first_name', 'requested_by__last_name', 'requested_by__email',
        ).order_by('-created_at')

        search = str(request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(pr_number__icontains=search)
                | Q(title__icontains=search)
                | Q(product_service__icontains=search)
                | Q(supplier_name__icontains=search)
                | Q(project_department__icontains=search)
            )

        try:
            requested_limit = int(request.query_params.get('limit') or 500)
        except (TypeError, ValueError):
            requested_limit = 500
        limit = max(50, min(requested_limit, 2000))

        rows = []
        for requisition in queryset[:limit]:
            issued_by = requisition.issued_by
            requested_by = requisition.requested_by
            rows.append({
                'id': requisition.id,
                'pr_number': requisition.pr_number,
                'status': requisition.status,
                'status_display': requisition.get_status_display(),
                'vendor': requisition.vendor_id,
                'vendor_name': requisition.vendor.name if requisition.vendor else '',
                'supplier_name': requisition.supplier_name,
                'project_department': requisition.project_department,
                'product_service': requisition.product_service,
                'title': requisition.title,
                'total_price': requisition.total_price,
                'net_total_excl_vat': requisition.net_total_excl_vat,
                'estimated_budget': requisition.estimated_budget,
                'budget_currency': requisition_budget(requisition)[1],
                'currency': requisition.currency,
                'issued_by_name': (
                    issued_by.get_full_name().strip() if issued_by and issued_by.get_full_name().strip()
                    else (issued_by.email if issued_by else '')
                ),
                'requested_by_name': (
                    requested_by.get_full_name().strip() if requested_by and requested_by.get_full_name().strip()
                    else (requested_by.email if requested_by else '')
                ),
                'description_reason': requisition.description_reason,
                'category': requisition.category,
                'required_date': requisition.required_date,
                'items': requisition.items,
                'purchase_recommendation': requisition.purchase_recommendation,
                'project_details': requisition.project_details,
                'project': requisition.project,
                'enterprise_project': requisition.enterprise_project_id,
                'created_at': requisition.created_at,
            })

        return Response(rows)

    @action(detail=False, methods=['get'], url_path='available-projects')
    def available_projects(self, request):
        """Unified procurement-master and company-core projects for PO linkage."""
        queryset = Project.objects.select_related(
            'cost_center', 'project_manager', 'lead_engineer'
        ).prefetch_related('team_members', 'budgets').order_by('project_number', 'project_name')
        core_queryset = CoreProject.objects.all().order_by('code', 'name')

        search = str(request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(
                Q(project_number__icontains=search)
                | Q(project_name__icontains=search)
            )
            core_queryset = core_queryset.filter(
                Q(code__icontains=search) | Q(name__icontains=search)
            )

        master_projects = ProjectListSerializer(
            queryset,
            many=True,
            context=self.get_serializer_context(),
        ).data
        for project in master_projects:
            project['source'] = 'procurement_master'

        master_numbers = {
            str(project['project_number']).strip().lower()
            for project in master_projects
        }
        core_projects = [
            {
                'id': f'core:{project.id}',
                'source_project_id': str(project.id),
                'source': 'core',
                'project_number': project.code,
                'project_name': project.name,
                'status': project.status,
                'status_display': project.get_status_display(),
                'client_name': project.client_name,
                'is_active': project.status not in {'cancelled'},
            }
            for project in core_queryset
            if str(project.code).strip().lower() not in master_numbers
        ]
        combined = [*master_projects, *core_projects]
        combined.sort(key=lambda project: (
            str(project.get('project_number') or '').lower(),
            str(project.get('project_name') or '').lower(),
        ))
        return Response(combined)

    @action(detail=False, methods=['post'], url_path='create-project')
    def create_project(self, request):
        """Create a minimal master project while preparing a Purchase Order."""
        source_project_id = request.data.get('source_project_id')
        source_project = None
        if source_project_id:
            source_project = CoreProject.objects.filter(pk=source_project_id).first()
            if source_project is None:
                return Response(
                    {'source_project_id': 'The selected company project was not found.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

        project_number = str(
            source_project.code if source_project else request.data.get('project_number') or ''
        ).strip()
        project_name = str(
            source_project.name if source_project else request.data.get('project_name') or request.data.get('title') or ''
        ).strip()
        errors = {}
        if not project_number:
            errors['project_number'] = 'Project number is required.'
        if not project_name:
            errors['project_name'] = 'Project title is required.'
        if errors:
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        existing = Project.objects.filter(project_number__iexact=project_number).first()
        if existing:
            if source_project:
                payload = ProjectListSerializer(existing, context=self.get_serializer_context()).data
                payload['source'] = 'procurement_master'
                return Response(payload, status=status.HTTP_200_OK)
            return Response(
                {'project_number': f'Project number {existing.project_number} already exists.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        project_data = {
            'project_number': project_number,
            'project_name': project_name,
            'enterprise_project': source_project.pk if source_project else None,
        }
        if source_project:
            project_data.update({
                'client_name': source_project.client_name,
                'status': source_project.status if source_project.status in {
                    'planning', 'active', 'on_hold', 'completed', 'cancelled'
                } else 'planning',
            })
        serializer = ProjectListSerializer(
            data=project_data,
            context=self.get_serializer_context(),
        )
        serializer.is_valid(raise_exception=True)
        project = serializer.save()
        payload = ProjectListSerializer(project, context=self.get_serializer_context()).data
        payload['source'] = 'procurement_master'
        return Response(payload, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['post'], url_path='reserve-number')
    def reserve_number(self, request):
        """Reserve the next authoritative PO number for a selected PR."""
        pr_id = request.data.get('pr_reference')
        if not pr_id:
            return Response(
                {'pr_reference': 'Select an existing Purchase Requisition.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            requisition = PurchaseRequisition.objects.get(pk=pr_id)
            po_number = PurchaseOrderNumberService.next_for_requisition(requisition.pr_number)
        except PurchaseRequisition.DoesNotExist:
            return Response(
                {'pr_reference': 'The selected Purchase Requisition was not found.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        except ValueError as exc:
            return Response({'pr_reference': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            'po_number': po_number,
            'pr_reference': str(requisition.id),
            'pr_number': requisition.pr_number,
        })

    @action(
        detail=False,
        methods=['post'],
        url_path='import-excel',
        parser_classes=[MultiPartParser, FormParser],
    )
    def import_excel(self, request):
        """Preview or upsert the authoritative PO register with PR linkage."""
        upload = request.FILES.get('file')
        if not upload:
            return Response({'error': 'Select an Excel file to import.'}, status=status.HTTP_400_BAD_REQUEST)
        dry_run = str(request.data.get('dry_run', 'true')).strip().lower() not in {'false', '0', 'no'}
        from .services.po_excel_import import POExcelImportError, import_po_workbook
        try:
            result = import_po_workbook(upload, user=request.user, dry_run=dry_run)
        except POExcelImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result, status=status.HTTP_200_OK)
    
    @action(detail=True, methods=['post'])
    def send_to_vendor(self, request, pk=None):
        from .services.vendor_transmission import transmit_purchase_order

        order, attempt, replayed = transmit_purchase_order(self.get_object(), request.user, request.data)
        payload = self.get_serializer(order).data
        payload.update({
            'message': (
                'The email transport accepted this Purchase Order. Vendor receipt is not yet confirmed.'
            ),
            'transmission': attempt,
            'replayed': replayed,
            'database_confirmed': True,
        })
        return Response(payload)

    @action(detail=True, methods=['post'], url_path='reconcile-transmission')
    def reconcile_transmission(self, request, pk=None):
        from .services.vendor_transmission import reconcile_vendor_transmission

        order, attempt = reconcile_vendor_transmission(self.get_object(), request.user, request.data)
        payload = self.get_serializer(order).data
        payload.update({
            'message': (
                'Transmission evidence reconciled. No automatic resend was performed.'
            ),
            'transmission': attempt,
        })
        return Response(payload)
    
    @action(detail=True, methods=['post'])
    def acknowledge(self, request, pk=None):
        from django.db import transaction
        from .services.purchase_order_lifecycle import lock_purchase_order, validate_purchase_order_transition

        with transaction.atomic():
            po = lock_purchase_order(self.get_object())
            if po.status != 'sent':
                raise ValidationError({'error': 'Only sent POs can be acknowledged'})
            validate_purchase_order_transition(po, 'acknowledged')
            po.status = 'acknowledged'
            po.save(update_fields=['status', 'updated_at'])
            return Response(self.get_serializer(po).data)
    @action(detail=True, methods=['get'], url_path='receiving-summary')
    def receiving_summary(self, request, pk=None):
        from .services.receiving import receiving_summary
        po = self.get_object()
        response = Response(receiving_summary(po, request=request))
        response['Cache-Control'] = 'private, no-store'
        return response

    @action(detail=True, methods=['post'], url_path='receiving-basis')
    def receiving_basis(self, request, pk=None):
        from .services.receiving import review_receiving_basis
        response = Response(review_receiving_basis(self.get_object(), request))
        response['Cache-Control'] = 'private, no-store'
        return response
    
    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        total = self.get_queryset().count()
        draft = self.get_queryset().filter(status='draft').count()
        sent = self.get_queryset().filter(status='sent').count()
        acknowledged = self.get_queryset().filter(status='acknowledged').count()
        completed = self.get_queryset().filter(status='completed').count()
        
        total_value = self.get_queryset().aggregate(
            total=Sum('total_amount')
        )['total'] or 0
        
        by_vendor = self.get_queryset().values('vendor__name').annotate(
            count=Count('id'),
            total=Sum('total_amount')
        ).order_by('-total')[:5]
        
        recent = self.get_queryset()[:5]
        recent_serializer = self.get_serializer(recent, many=True)
        
        return Response({
            'totals': {
                'total': total,
                'draft': draft,
                'sent': sent,
                'acknowledged': acknowledged,
                'completed': completed,
                'total_value': float(total_value)
            },
            'top_vendors': list(by_vendor),
            'recent': recent_serializer.data
        })
    @action(detail=False, methods=['get'], url_path='by_number/(?P<po_number>[^/.]+)')
    def by_number(self, request, po_number=None):
        if not po_number:
            return Response(
                {'error': 'PO number is required'},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            po = PurchaseOrder.objects.select_related('vendor').get(po_number=po_number)
            return Response({
                'id': str(po.id),
                'po_number': po.po_number,
                'status': po.status,
                'vendor_name': po.vendor.name if po.vendor else None,
                'vendor_id': str(po.vendor.id) if po.vendor else None,
                'total_amount': str(po.total_amount) if po.total_amount else '0',
                'currency': po.currency,
                'title': po.title,
                'description': po.description,
                'created_at': po.created_at.isoformat() if po.created_at else None
            })
        except PurchaseOrder.DoesNotExist:
            return Response(
                {'error': f'Purchase Order with number "{po_number}" not found'},
                status=status.HTTP_404_NOT_FOUND
            )


class ReceiptPagination(PageNumberPagination):
    # Keep the existing default for older consumers; new clients can request small pages.
    page_size = 500
    page_size_query_param = 'page_size'
    max_page_size = 200


class ReceiptViewSet(viewsets.ModelViewSet):
    """Goods Receipt management secured by procurement receipt access."""

    queryset = Receipt.objects.all().select_related(
        'purchase_order', 'received_by', 'purchase_order__vendor',
        'purchase_order__project', 'purchase_order__enterprise_project',
    ).order_by('-created_at')
    serializer_class = ReceiptSerializer
    pagination_class = ReceiptPagination
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement_receipts'
    business_approval_actions = {'accept', 'reject_delivery'}
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    def destroy(self, request, *args, **kwargs):
        from .services.receiving import delete_pending_receipt
        delete_pending_receipt(self.get_object(), request)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=False, methods=['get'], url_path='available-orders')
    def available_orders(self, request):
        from apps.rbac.action_policy import request_action_allowed
        from .services.receiving import OPEN_STATUSES, receiving_summary

        if not request_action_allowed(request, 'procurement_orders', 'read'):
            raise PermissionDenied('Purchase order read access is required.')
        queue = request.query_params.get('queue', 'awaiting')
        if queue not in {'awaiting', 'reconciliation'}:
            raise ValidationError({'queue': 'Choose awaiting or reconciliation.'})
        queryset = PurchaseOrder.objects.filter(status__in=OPEN_STATUSES if queue == 'awaiting' else ['completed']).select_related('vendor').prefetch_related('receipts').order_by('-created_at', '-id')
        search = str(request.query_params.get('search') or '').strip()
        if search:
            queryset = queryset.filter(Q(po_number__icontains=search) | Q(title__icontains=search) | Q(vendor__name__icontains=search))
        rows = []
        for order in queryset:
            summary = receiving_summary(order, request=request)
            if summary['status'] == 'complete':
                continue
            rows.append({'id': str(order.pk), 'po_number': order.po_number, 'title': order.title,
                         'vendor_name': order.vendor.name, 'status': order.status, 'currency': order.currency,
                         'updated_at': order.updated_at.isoformat(), 'receiving': summary})
        page = self.paginate_queryset(rows)
        response = self.get_paginated_response(page)
        response['Cache-Control'] = 'private, no-store'
        return response

    @action(detail=False, methods=['post'], url_path='reconcile')
    def reconcile(self, request):
        context = {**self.get_serializer_context(), 'receipt_reconciliation': True}
        serializer = self.get_serializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_201_CREATED)
    
    def get_queryset(self):
        from .services.receipt_inspection import apply_queue, filter_receipts, order_receipts, selected_queue
        queryset = filter_receipts(super().get_queryset(), self.request.query_params)
        if self.action != 'inspection_summary':
            queryset = apply_queue(queryset, selected_queue(self.request.query_params))
        return order_receipts(queryset, self.request.query_params)

    @action(detail=False, methods=['get'], url_path='inspection-summary')
    def inspection_summary(self, request):
        from .services.receipt_inspection import inspection_summary
        response = Response(inspection_summary(self.get_queryset(), request))
        response['Cache-Control'] = 'private, no-store'
        return response
    
    @action(detail=True, methods=['post'])
    def submit(self, request, pk=None):
        receipt = self.get_object()
        response_data = dict(self.get_serializer(receipt).data)
        response_data.update({
            'database_confirmed': True,
            'message': (
                f'Goods Receipt {receipt.receipt_number} was saved in the database '
                'and submitted successfully.'
            ),
        })
        return Response(response_data)

    @action(detail=True, methods=['post'])
    def confirm_delivery(self, request, pk=None):
        from .services.receiving import confirm_receipt_delivery
        return Response(self.get_serializer(confirm_receipt_delivery(self.get_object(), request)).data)

    @action(detail=True, methods=['post'])
    def accept(self, request, pk=None):
        from .services.receiving import decide_receipt
        return Response(self.get_serializer(decide_receipt(self.get_object(), request, accept=True)).data)
    
    @action(detail=True, methods=['post'])
    def reject_delivery(self, request, pk=None):
        from .services.receiving import decide_receipt
        return Response(self.get_serializer(decide_receipt(self.get_object(), request, accept=False)).data)

    @action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        raise ValidationError({'error': 'Cancellation is not available for this Goods Receipt model.'})
    
    @action(detail=False, methods=['get'])
    def dashboard(self, request):
        total = self.get_queryset().count()
        pending = self.get_queryset().filter(status='pending').count()
        accepted = self.get_queryset().filter(status='accepted').count()
        rejected = self.get_queryset().filter(status='rejected').count()
        
        quality_passed = self.get_queryset().filter(quality_check_passed=True).count()
        quality_failed = self.get_queryset().filter(quality_check_passed=False).count()
        
        recent = self.get_queryset()[:5]
        recent_serializer = self.get_serializer(recent, many=True)
        
        return Response({
            'totals': {
                'total': total,
                'pending': pending,
                'accepted': accepted,
                'rejected': rejected,
                'quality_passed': quality_passed,
                'quality_failed': quality_failed
            },
            'recent': recent_serializer.data
        })


@action(detail=False, methods=['get'])
def get_categories(request):
    categories = [
        {'code': code, **data}
        for code, data in PROCUREMENT_CATEGORIES.items()
    ]
    serializer = ProcurementCategorySerializer(categories, many=True)
    return Response(serializer.data)


class PODocumentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for PODocument — read-only list/detail plus the AI extraction action.
    The `extract_from_pdf` action is the primary entry point: it accepts a PDF
    upload, stores it in S3, runs the AI extractor, and returns the result.
    
    🔒 SECURITY: Requires 'procurement_orders' module access (soft-coded from rbac_config.py)
    """

    queryset = PODocument.objects.all().order_by('-created_at')
    serializer_class = PODocumentSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement_orders'
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    @action(detail=False, methods=['get'], url_path='approval-employees')
    def approval_employees(self, request):
        """Search public work identities without granting broader HR access."""
        from .services.approval_employee_directory import approval_employee_directory

        return Response(approval_employee_directory(request.query_params))

    def get_queryset(self):
        queryset = super().get_queryset().filter(uploaded_by=self.request.user)
        if str(self.request.query_params.get('pending_reconciliation', '')).lower() == 'true':
            queryset = queryset.filter(
                confirmed_po__isnull=True, document_type='purchase_order',
                extracted_data__reconciliation_required=True,
            )
        return queryset

    def partial_update(self, request, pk=None):
        """Review a retained upload without manufacturing approval or a PO."""
        from django.db import transaction
        from .services.po_document_review import reviewed_document_fields

        document = self.get_object()
        review = PODocumentReviewSerializer(data=request.data, partial=True)
        review.is_valid(raise_exception=True)
        with transaction.atomic():
            document = self.get_queryset().select_for_update().get(pk=document.pk)
            if document.confirmed_po_id or document.document_type != 'purchase_order':
                return Response({'error': 'Edit the linked purchase order instead.'}, status=status.HTTP_409_CONFLICT)
            document.extracted_data = reviewed_document_fields(
                document.extracted_data, review.validated_data, user=request.user,
            )
            document.save(update_fields=['extracted_data', 'updated_at'])
        return Response(self.get_serializer(document).data)

    @action(detail=True, methods=['post'], url_path='reconcile')
    def reconcile(self, request, pk=None):
        """Explicitly complete a saved upload using its reviewed fields."""
        from .services.po_document_reconciliation import reconcile_saved_po_document

        document = self.get_object()
        mapping = PODocumentReconcileSerializer(data=request.data)
        mapping.is_valid(raise_exception=True)
        return Response(reconcile_saved_po_document(document.pk, request, mapping.validated_data))

    def destroy(self, request, pk=None):
        """Remove a pending upload; linked orders use the purchase order endpoint."""
        from django.db import transaction
        from .services.procurement_lifecycle import schedule_source_cleanup

        document = self.get_object()
        with transaction.atomic():
            document = self.get_queryset().select_for_update().get(pk=document.pk)
            if document.confirmed_po_id or document.document_type != 'purchase_order':
                return Response({'error': 'Delete the linked purchase order instead.'}, status=status.HTTP_409_CONFLICT)
            key = document.s3_key
            document.delete()
            schedule_source_cleanup([key])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['get'], url_path='content')
    def content(self, request, pk=None):
        """Read an authorized stored source PDF for preview or download."""
        from django.core.files.storage import default_storage
        from django.http import FileResponse
        document = self.get_object()
        if not document.s3_key:
            return Response({'error': 'The source PDF is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            source = default_storage.open(document.s3_key, 'rb')
        except FileNotFoundError:
            return Response({'error': 'The source PDF is unavailable.'}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            return Response({'error': 'The saved PDF could not be loaded. Please retry.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        response = FileResponse(source, content_type='application/pdf', as_attachment=False, filename=document.original_filename)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        return response

    @action(detail=False, methods=['post'], url_path='extract_from_pdf',
            parser_classes=[MultiPartParser, FormParser])
    def extract_from_pdf(self, request):
        """
        POST /api/v1/procurement/po-documents/extract_from_pdf/

        Multipart form fields:
            file  G�� PDF file (required)

        Returns structured JSON with all extractable PO/PR fields plus
        S3 storage reference and extraction metadata.
        """
        import logging
        logger = logging.getLogger(__name__)

        pdf_file = request.FILES.get('file')
        if not pdf_file:
            return Response(
                {'error': 'No file provided. Send a PDF as multipart/form-data field "file".'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        allowed_types = ['application/pdf', 'application/x-pdf']
        content_type = getattr(pdf_file, 'content_type', '') or ''
        if content_type not in allowed_types and not pdf_file.name.lower().endswith('.pdf'):
            return Response(
                {'error': 'Only PDF files are supported.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        doc = PODocument.objects.create(
            original_filename=pdf_file.name,
            file_size_bytes=pdf_file.size,
            extraction_status='processing',
            uploaded_by=request.user,
        )

        try:
            from .services.po_ai_extractor import extract_po_from_pdf

            pdf_bytes = pdf_file.read()
            result = extract_po_from_pdf(
                pdf_bytes=pdf_bytes,
                original_filename=pdf_file.name,
                user_id=str(request.user.id),
            )

            doc.s3_key = result.get('s3_key', '')
            doc.s3_url = result.get('s3_url', '')
            doc.extraction_status = result.get('extraction_status', 'failed')
            doc.extraction_error = result.get('error', '') or ''

            extracted = result.get('extracted_data', {})
            doc.extracted_data = extracted
            doc.document_type = extracted.get('document_type', 'unknown')
            doc.save()

            if not result.get('success'):
                return Response(
                    {
                        'success': False,
                        'document_id': str(doc.id),
                        'error': result.get('error', 'Extraction failed'),
                    },
                    status=status.HTTP_422_UNPROCESSABLE_ENTITY,
                )

            return Response(
                {
                    'success': True,
                    'document_id': str(doc.id),
                    's3_key': doc.s3_key,
                    's3_url': doc.s3_url,
                    'extraction_status': doc.extraction_status,
                    'document_type': doc.document_type,
                    'raw_text_length': result.get('raw_text_length', 0),
                    'extracted_data': extracted,
                },
                status=status.HTTP_200_OK,
            )

        except Exception as exc:
            logger.exception('[PODocumentViewSet] Unhandled extraction error')
            doc.extraction_status = 'failed'
            doc.extraction_error = str(exc)
            doc.save()
            return Response(
                {'success': False, 'document_id': str(doc.id), 'error': str(exc)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @action(detail=False, methods=['post'], url_path='preview_signed_pdf',
            parser_classes=[MultiPartParser, FormParser])
    def preview_signed_pdf(self, request):
        """Review PO, supplier and approval candidates without saving an upload."""
        from .services.po_pdf_approval import POApprovalPreviewError
        from .services.signed_po_pdf_import import SignedPOImportError, preview_signed_po_pdf

        pdf_file = request.FILES.get('file')
        if not pdf_file:
            return Response({'error': 'Select a signed PDF file to preview.'}, status=status.HTTP_400_BAD_REQUEST)
        if pdf_file.size > 15 * 1024 * 1024:
            return Response({'error': 'PDF file must not exceed 15 MB.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            result = preview_signed_po_pdf(pdf_file.read(), filename=pdf_file.name, pr_id=request.data.get('pr_id'))
        except (POApprovalPreviewError, SignedPOImportError) as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(result)

    @action(detail=False, methods=['post'], url_path='import_signed_pdf',
            parser_classes=[MultiPartParser, FormParser])
    def import_signed_pdf(self, request):
        """Import, reconcile, persist, and verify a signed Purchase Order PDF."""
        import logging
        from pathlib import Path
        from uuid import uuid4

        from apps.rbac.action_policy import request_action_allowed
        pdf_file = request.FILES.get('file')
        if not pdf_file:
            return Response({'error': 'Select a signed PDF file to import.'}, status=status.HTTP_400_BAD_REQUEST)
        if pdf_file.size > 15 * 1024 * 1024:
            return Response({'error': 'PDF file must not exceed 15 MB.'}, status=status.HTTP_400_BAD_REQUEST)
        from .services.signed_po_pdf_import import SignedPOImportError, import_signed_po_pdf
        try:
            raw_review = request.data.get('reviewed_fields')
            reviewed_fields = None
            if raw_review is not None:
                try:
                    review_data = json.loads(raw_review)
                except (TypeError, ValueError) as exc:
                    raise SignedPOImportError('PO corrections must be a valid JSON object.') from exc
                review = PODocumentReviewSerializer(data=review_data)
                review.is_valid(raise_exception=True)
                reviewed_fields = review.validated_data
            evidence = {}
            for key in ('signature_verified', 'stamp_verified'):
                value = str(request.data.get(key, 'false')).lower().strip()
                if reviewed_fields is not None and value not in {'true', 'false', '1', '0'}:
                    raise SignedPOImportError('PO signature and stamp confirmations must be true or false.')
                evidence[key] = value in {'true', '1'} if reviewed_fields is not None else value == 'true'
            from contextlib import nullcontext
            from .services.atomic_source_import import atomic_source_import
            with atomic_source_import() if reviewed_fields is not None else nullcontext():
                result = import_signed_po_pdf(
                    pdf_file.read(), filename=pdf_file.name, user=request.user, **evidence,
                    approved_by_name=request.data.get('approved_by_name', ''),
                    approved_by_title=request.data.get('approved_by_title', ''),
                    approved_date=request.data.get('approved_date', ''),
                    allow_existing_update=request_action_allowed(request, 'procurement_orders', 'update'),
                    pr_id=request.data.get('pr_id'), reviewed_fields=reviewed_fields,
                    require_complete=reviewed_fields is not None,
                    register_missing_vendor=True,
                    allow_vendor_create=request_action_allowed(request, 'procurement_vendors', 'create'),
                )
        except SignedPOImportError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except APIException:
            raise
        except Exception as exc:
            error_reference = uuid4().hex
            error_location = 'unknown'
            error_traceback = exc.__traceback__
            while error_traceback is not None:
                frame = error_traceback.tb_frame
                if frame.f_globals.get('__name__', '').startswith(('apps.', 'config.')):
                    error_location = (
                        f'{Path(frame.f_code.co_filename).name}:'
                        f'{frame.f_code.co_name}:{error_traceback.tb_lineno}'
                    )
                error_traceback = error_traceback.tb_next
            # This header can be shared without the exception message, source
            # contents, storage URLs, or credentials in the private traceback.
            logging.getLogger(__name__).exception(
                'Signed PO PDF import failed (reference=%s, user=%s, exception_type=%s, location=%s)',
                error_reference, request.user.pk, type(exc).__name__, error_location,
            )
            return Response({
                'error': (
                    'The signed PO PDF could not be imported because of a server error. '
                    'Please retry. If it still fails, contact support with reference '
                    f'{error_reference}.'
                ),
                'code': 'signed_po_import_failed',
                'error_reference': error_reference,
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        return Response(result, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='confirm_po')
    def confirm_po(self, request, pk=None):
        doc = self.get_object()
        po_id = request.data.get('purchase_order_id')
        if not po_id:
            return Response({'error': 'purchase_order_id required'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            po = PurchaseOrder.objects.get(pk=po_id)
        except PurchaseOrder.DoesNotExist:
            return Response({'error': 'PurchaseOrder not found'}, status=status.HTTP_404_NOT_FOUND)

        doc.confirmed_po = po
        doc.save(update_fields=['confirmed_po'])
        return Response({'success': True, 'document_id': str(doc.id), 'purchase_order_id': str(po.id)})


class CostCenterViewSet(viewsets.ModelViewSet):
    """
    Cost Center API - Master organizational cost center registry.
    Soft-coded for departmental budget tracking and financial reporting.
    
    =��� SECURITY: Requires 'procurement' module access (soft-coded from rbac_config.py)
    """
    queryset = CostCenter.objects.all()
    serializer_class = CostCenterSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement'
    filterset_fields = ['department', 'division', 'is_active']
    search_fields = ['code', 'name', 'department', 'division']
    ordering_fields = ['code', 'name', 'department', 'created_at']
    ordering = ['code']
    
    def get_queryset(self):
        queryset = super().get_queryset()
        
        if self.request.query_params.get('active_only') == 'true':
            queryset = queryset.filter(is_active=True)
        
        parent_id = self.request.query_params.get('parent')
        if parent_id:
            queryset = queryset.filter(parent_id=parent_id)
        
        return queryset.select_related('parent', 'manager')


class BudgetViewSet(viewsets.ModelViewSet):
    """
    Budget Allocation API - Project budget lines with spend tracking.
    Soft-coded for professional financial control and variance analysis.
    
    =��� SECURITY: Requires 'procurement' module access (soft-coded from rbac_config.py)
    """
    queryset = Budget.objects.all()
    serializer_class = BudgetSerializer
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement'
    business_approval_actions = {'approve'}
    filterset_fields = ['project', 'category', 'fiscal_year', 'is_approved']
    search_fields = ['project__project_number', 'project__project_name', 'description']
    ordering_fields = ['category', 'allocated_amount', 'fiscal_year', 'created_at']
    ordering = ['project', 'category']
    
    def get_queryset(self):
        queryset = super().get_queryset()
        
        if self.request.query_params.get('approved_only') == 'true':
            queryset = queryset.filter(is_approved=True)
        
        if self.request.query_params.get('current_year') == 'true':
            from django.utils import timezone
            current_year = timezone.now().year
            queryset = queryset.filter(fiscal_year=current_year)
        
        return queryset.select_related('project', 'cost_center', 'approved_by')
    
    @action(detail=True, methods=['post'])
    @guarded_business_approval('procurement')
    def approve(self, request, pk=None):
        budget = self.get_object()
        budget.is_approved = True
        budget.approved_by = request.user
        budget.approved_at = timezone.now()
        budget.save(update_fields=['is_approved', 'approved_by', 'approved_at'])
        return Response({'success': True, 'budget_id': str(budget.id)})


class ProjectViewSet(viewsets.ModelViewSet):
    """
    Project Master Registry API - Central project database.
    Professional project-based procurement with budget tracking.
    
    Features:
      - List/Detail views with different serializers
      - Project-based PO aggregation
      - Budget tracking and variance analysis
      - Invoice reconciliation (A/P + A/R)
      - Soft-coded filtering and search
    
    =��� SECURITY: Requires 'procurement' module access (soft-coded from rbac_config.py)
    """
    queryset = Project.objects.all()
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = 'procurement'
    permission_action = None
    filterset_fields = ['status', 'project_type', 'is_active', 'is_billable', 'health_status']
    search_fields = ['project_number', 'project_name', 'client_name', 'description']
    ordering_fields = ['project_number', 'project_name', 'start_date', 'created_at', 'status']
    ordering = ['-created_at']
    
    def get_serializer_class(self):
        if self.action in {'retrieve', 'create', 'update', 'partial_update'}:
            return ProjectDetailSerializer
        return ProjectListSerializer
    
    def get_queryset(self):
        queryset = super().get_queryset()
        
        if self.request.query_params.get('active_only', 'true') == 'true':
            queryset = queryset.filter(is_active=True)
        
        if self.request.query_params.get('my_projects') == 'true':
            queryset = queryset.filter(
                Q(project_manager=self.request.user) |
                Q(lead_engineer=self.request.user) |
                Q(team_members=self.request.user)
            ).distinct()
        
        health = self.request.query_params.get('health')
        if health:
            queryset = queryset.filter(health_status=health)
        
        return queryset.select_related(
            'cost_center', 'project_manager', 'lead_engineer', 'enterprise_project'
        ).prefetch_related('team_members', 'budgets')

    @action(
        detail=False, methods=['get'], url_path='relationship-report',
        permission_classes=[IsAuthenticated, CommercialModulePermission],
    )
    def relationship_report(self, request):
        """Preview unresolved canonical links without mutating project data."""
        return Response(build_project_reconciliation_payload())

    @action(
        detail=False, methods=['get'], url_path='link-workspace',
        permission_classes=[IsAuthenticated, CommercialModulePermission, HasModuleAccess],
    )
    def link_workspace(self, request):
        """List project choices and all saved POs for an explicit connection."""
        from apps.rbac.action_policy import request_action_allowed
        from .services.project_link_workspace import build_project_link_workspace

        payload = build_project_link_workspace(request.query_params, request.user)
        payload['permissions'] = {
            'can_connect': request_action_allowed(request, 'procurement', 'update'),
            'can_create_po': (
                request_action_allowed(request, 'procurement', 'update')
                and request_action_allowed(request, 'procurement_orders', 'create')
            ),
        }
        return Response(payload)

    @action(
        detail=False, methods=['post'], url_path='prepare-folder-project', permission_action='update',
        permission_classes=[IsAuthenticated, CommercialModulePermission, HasModuleAccess],
    )
    def prepare_folder_project(self, request):
        from apps.rbac.action_policy import request_action_allowed
        from .services.project_link_workspace import (
            FolderProjectSerializer, canonical_project_payload, prepare_folder_project,
        )
        if not request_action_allowed(request, 'procurement_orders', 'create'):
            raise PermissionDenied('Purchase Order create permission is required.')
        payload = FolderProjectSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        project = prepare_folder_project(user=request.user, **payload.validated_data)
        return Response(canonical_project_payload(project))

    @action(
        detail=False, methods=['post'], url_path='connect-folder-order', permission_action='update',
        permission_classes=[IsAuthenticated, CommercialModulePermission, HasModuleAccess],
    )
    def connect_folder_order(self, request):
        from .services.project_link_workspace import FolderOrderSerializer, connect_folder_order
        payload = FolderOrderSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            result = connect_folder_order(user=request.user, **payload.validated_data)
        except DjangoValidationError as exc:
            raise ValidationError(getattr(exc, 'message_dict', None) or exc.messages) from exc
        return Response(result)

    @action(
        detail=False, methods=['post'], url_path='resolve-relationship',
        permission_classes=[IsAuthenticated, CommercialModulePermission],
    )
    def resolve_relationship(self, request):
        """Manually assign a canonical project with an immutable audit trail."""
        record_type = request.data.get('record_type')
        record_id = request.data.get('record_id')
        enterprise_project_id = request.data.get('enterprise_project_id')
        if not record_type or not record_id or not enterprise_project_id:
            raise ValidationError({
                'detail': 'record_type, record_id, and enterprise_project_id are required.'
            })
        try:
            expected = {'expected_project_id': request.data['expected_project_id']} if 'expected_project_id' in request.data else {}
            result = resolve_project_relationship(
                record_type=record_type,
                record_id=record_id,
                enterprise_project_id=enterprise_project_id,
                user=request.user,
                reason=str(request.data.get('reason') or ''),
                **expected,
            )
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or getattr(exc, 'messages', None)
            raise ValidationError(detail) from exc
        return Response(result)

    @action(
        detail=False, methods=['post'], url_path='relationship-exception',
        permission_classes=[IsAuthenticated, CommercialModulePermission],
    )
    def save_relationship_exception(self, request):
        """Retain an operator's exception without changing the commercial record."""
        try:
            result = save_project_relationship_exception(
                record_type=request.data.get('record_type'), record_id=request.data.get('record_id'),
                user=request.user, reason=request.data.get('reason'),
            )
        except DjangoValidationError as exc:
            raise ValidationError(getattr(exc, 'message_dict', None) or exc.messages) from exc
        return Response(result, status=status.HTTP_201_CREATED)

    @action(
        detail=False, methods=['post'], url_path='resolve-invoice-po',
        permission_classes=[IsAuthenticated, CommercialModulePermission],
    )
    def resolve_invoice_po(self, request):
        """Record an operator-selected PO and evaluate the invoice evidence."""
        invoice_id = request.data.get('invoice_id')
        purchase_order_id = request.data.get('purchase_order_id')
        allocated_amount = request.data.get('allocated_amount')
        if not invoice_id or not purchase_order_id or allocated_amount in (None, ''):
            raise ValidationError({
                'detail': 'invoice_id, purchase_order_id, and allocated_amount are required.'
            })
        try:
            result = resolve_invoice_purchase_order(
                invoice_id=invoice_id,
                purchase_order_id=purchase_order_id,
                allocated_amount=allocated_amount,
                user=request.user,
                reason=str(request.data.get('reason') or ''),
            )
        except DjangoValidationError as exc:
            detail = getattr(exc, 'message_dict', None) or getattr(exc, 'messages', None)
            raise ValidationError(detail) from exc
        return Response(result, status=status.HTTP_201_CREATED)
    
    @action(detail=True, methods=['get'])
    def purchase_orders(self, request, pk=None):
        project = self.get_object()
        pos = project.purchase_orders.all().order_by('-created_at')
        serializer = PurchaseOrderSerializer(pos, many=True)
        return Response(serializer.data)
    
    @action(detail=True, methods=['get'])
    def financial_summary(self, request, pk=None):
        project = self.get_object()
        
        po_stats = project.purchase_orders.aggregate(
            total_count=Count('id'),
            total_value=Sum('total_amount'),
            invoiced_value=Sum('total_invoiced_amount'),
        )
        
        budget_stats = project.budgets.aggregate(
            total_allocated=Sum('allocated_amount'),
            approved_count=Count('id', filter=Q(is_approved=True)),
        )
        
        summary = {
            'project_number': project.project_number,
            'project_name': project.project_name,
            'contract_value': float(project.contract_value or 0),
            'contract_currency': project.contract_currency,
            'budgets': {
                'total_allocated': float(project.get_total_budget()),
                'approved_budget_lines': budget_stats['approved_count'],
                'total_spent': float(project.get_total_spent()),
                'remaining': float(project.get_total_budget() - project.get_total_spent()),
                'utilization_percentage': float(project.get_budget_utilization()),
                'is_over_budget': project.is_over_budget(),
            },
            'purchase_orders': {
                'count': po_stats['total_count'],
                'total_value': float(po_stats['total_value'] or 0),
                'invoiced_value': float(po_stats['invoiced_value'] or 0),
                'pending_invoice': float((po_stats['total_value'] or 0) - (po_stats['invoiced_value'] or 0)),
            },
            'health_status': project.health_status,
            'progress_percentage': float(project.progress_percentage),
        }
        
        return Response(summary)
    
    @action(detail=False, methods=['get'])
    def dashboard_stats(self, request):
        queryset = self.filter_queryset(self.get_queryset())
        
        stats = {
            'total_projects': queryset.count(),
            'active_projects': queryset.filter(status='active').count(),
            'completed_projects': queryset.filter(status='completed').count(),
            'projects_on_hold': queryset.filter(status='on_hold').count(),
            'health_breakdown': {
                'green': queryset.filter(health_status='green').count(),
                'yellow': queryset.filter(health_status='yellow').count(),
                'red': queryset.filter(health_status='red').count(),
            },
            'total_contract_value': queryset.aggregate(
                total=Sum('contract_value')
            )['total'] or 0,
        }
        
        return Response(stats)
