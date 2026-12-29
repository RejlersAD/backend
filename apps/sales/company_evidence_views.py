"""Company Evidence Library API (DEC-TP-003), behind the `sales_company_evidence` service.

GET    sales/company-evidence/                 list (read); ?include_retired=1 adds retired versions
POST   sales/company-evidence/                 upload a draft or, with `series`, a new version (create)
GET    sales/company-evidence/{id}/            one version (read)
PATCH  sales/company-evidence/{id}/            change a draft's metadata (update)
DELETE sales/company-evidence/{id}/            delete a draft (delete)
POST   sales/company-evidence/{id}/approve/    approve a draft; retires the previous version (approve)
POST   sales/company-evidence/{id}/retire/     retire an approved version (approve)
GET    sales/company-evidence/{id}/download/   the PDF (export)
"""
from django.http import FileResponse
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.rbac.action_policy import module_action_allowed
from apps.rbac.permissions import HasModuleAccess

from . import company_capabilities as register
from . import company_commercial_criteria as commercial
from . import company_evidence as library

MODULE = 'sales_company_evidence'


class CompanyEvidenceViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = MODULE
    # Retiring withdraws an approved document from every future proposal: an approval decision.
    business_approval_actions = {'approve', 'retire'}
    parser_classes = [JSONParser, MultiPartParser, FormParser]

    def list(self, request):
        include_retired = str(request.query_params.get('include_retired', '')).lower() in {'1', 'true', 'yes'}
        user = request.user
        return Response({
            'documents': library.list_documents(include_retired=include_retired),
            'categories': [{'code': code, **row} for code, row in library.categories().items()],
            'expiry_warning_days': library.EXPIRY_WARNING_DAYS,
            'permissions': {name: module_action_allowed(user, MODULE, name)
                            for name in ('create', 'update', 'approve', 'delete', 'export')},
        })

    def retrieve(self, request, pk=None):
        return Response(library.serialize(library.get_document(pk)))

    def create(self, request):
        payload = {key: request.data.get(key) for key in ('series', 'category', 'title', 'valid_from', 'valid_until', 'notes')}
        return Response(library.upload_document(request.user, request.FILES.get('file'), payload),
                        status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        data = request.data.dict() if hasattr(request.data, 'dict') else dict(request.data)
        return Response(library.update_draft(request.user, pk, data))

    def destroy(self, request, pk=None):
        library.delete_draft(request.user, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return Response(library.approve(request.user, pk))

    @action(detail=True, methods=['post'])
    def retire(self, request, pk=None):
        return Response(library.retire(request.user, pk, request.data))

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        handle, name = library.open_document(pk)
        return FileResponse(handle, as_attachment=True, filename=name, content_type='application/pdf')


class CompanyCapabilityViewSet(viewsets.ViewSet):
    """Capability Register, behind the same `sales_company_evidence` service.

    GET    sales/company-capabilities/                list (read); ?include_retired=1 adds retired entries
    POST   sales/company-capabilities/                add a draft (create)
    PATCH  sales/company-capabilities/{id}/           change a draft (update)
    DELETE sales/company-capabilities/{id}/           delete a draft (delete)
    POST   sales/company-capabilities/{id}/approve/   approve a draft (approve)
    POST   sales/company-capabilities/{id}/retire/    retire an approved entry (approve)
    """
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = MODULE
    business_approval_actions = {'approve', 'retire'}
    parser_classes = [JSONParser]

    def list(self, request):
        include_retired = str(request.query_params.get('include_retired', '')).lower() in {'1', 'true', 'yes'}
        user = request.user
        return Response({
            'capabilities': register.list_capabilities(include_retired=include_retired),
            'delivery_options': [{'code': code, 'label': label} for code, label in register.DELIVERY.items()],
            'permissions': {name: module_action_allowed(user, MODULE, name)
                            for name in ('create', 'update', 'approve', 'delete')},
        })

    def retrieve(self, request, pk=None):
        return Response(register.serialize(register.get_capability(pk)))

    def create(self, request):
        return Response(register.create_capability(request.user, dict(request.data)), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        return Response(register.update_draft(request.user, pk, dict(request.data)))

    def destroy(self, request, pk=None):
        register.delete_draft(request.user, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return Response(register.approve(request.user, pk))

    @action(detail=True, methods=['post'])
    def retire(self, request, pk=None):
        return Response(register.retire(request.user, pk, request.data))


class CommercialCriterionViewSet(viewsets.ViewSet):
    """Approved commercial criteria, behind their own `sales_commercial_criteria` service.

    The limits are confidential: every route, reading included, needs this service.
    GET    sales/commercial-criteria/                list (read); ?include_retired=1 adds retired versions
    POST   sales/commercial-criteria/                add a draft or the next version (create)
    PATCH  sales/commercial-criteria/{id}/           change a draft (update)
    DELETE sales/commercial-criteria/{id}/           delete a draft (delete)
    POST   sales/commercial-criteria/{id}/approve/   approve a draft; retires the previous version (approve)
    POST   sales/commercial-criteria/{id}/retire/    retire an approved version (approve)
    """
    permission_classes = [IsAuthenticated, HasModuleAccess]
    module_required = commercial.MODULE
    business_approval_actions = {'approve', 'retire'}
    parser_classes = [JSONParser]

    def list(self, request):
        include_retired = str(request.query_params.get('include_retired', '')).lower() in {'1', 'true', 'yes'}
        user = request.user
        return Response({
            'criteria': commercial.list_criteria(include_retired=include_retired),
            'criterion_options': [{'code': code, 'label': label} for code, label in commercial.CRITERIA.items()],
            'permissions': {name: module_action_allowed(user, commercial.MODULE, name)
                            for name in ('create', 'update', 'approve', 'delete')},
        })

    def retrieve(self, request, pk=None):
        return Response(commercial.serialize(commercial.get_criterion(pk)))

    def create(self, request):
        return Response(commercial.create_criterion(request.user, dict(request.data)), status=status.HTTP_201_CREATED)

    def partial_update(self, request, pk=None):
        return Response(commercial.update_draft(request.user, pk, dict(request.data)))

    def destroy(self, request, pk=None):
        commercial.delete_draft(request.user, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'])
    def approve(self, request, pk=None):
        return Response(commercial.approve(request.user, pk))

    @action(detail=True, methods=['post'])
    def retire(self, request, pk=None):
        return Response(commercial.retire(request.user, pk, request.data))
