"""Endpoints for an AI project's Enterprise project link: the Project pulse card and smart setup."""
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .ai_project_link import linked_project, project_snapshot, setup_suggestions
from .ai_workspace_models import AIWorkspace, AIWorkspaceDocument
from .intelligence_knowledge import ALLOWED, MAX_BYTES


class AIWorkspaceProjectPulseView(APIView):
    """GET: the linked project's live snapshot for this person; owners also get setup suggestions."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from .ai_workspace_views import workspace_for
        workspace, role = workspace_for(request.user, workspace_id)
        if not workspace.enterprise_project_id:
            return Response({'linked': False})
        project = linked_project(request.user, workspace)
        if not project:
            return Response({'linked': True, 'visible': False,
                             'reason': "This AI project is linked to a RADAI project you can't open, so its records aren't shown to you."})
        data = {'linked': True, 'visible': True, 'snapshot': project_snapshot(request.user, project)}
        if role == 'owner':
            data['suggestions'] = setup_suggestions(workspace, project)
        return Response(data)


class AIWorkspaceProjectDocumentImportView(APIView):
    """POST {document_id}: copy one of the linked project's documents into this AI project's knowledge (owner)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, workspace_id):
        from . import ai_connectors
        from .ai_workspace_views import audit, document_payload, process_document, workspace_for
        workspace, _role = workspace_for(request.user, workspace_id, minimum='owner')
        project = linked_project(request.user, workspace)
        if not project:
            raise PermissionDenied('Link a RADAI project you can open first.')
        from django.apps import apps
        ProjectDocument = apps.get_model('project_control.ProjectDocument')
        document_id = str(request.data.get('document_id') or '')[:64]
        source = ProjectDocument.objects.filter(pk=document_id if document_id.isdigit() else None,
                                                project=project, is_deleted=False).first()
        if not source:
            raise ValidationError({'document_id': 'Choose a document of the linked project.'})
        # The connector re-checks project access and module rights before reading the file.
        filename, content, content_type, _provenance = ai_connectors.fetch(request.user, 'project_documents', source.pk)
        name = Path(filename).name
        if Path(name).suffix.lower() not in ALLOWED or not content or len(content) > MAX_BYTES:
            raise ValidationError({'document_id': 'Only PDF, DOCX, XLSX, CSV or TXT files up to 12 MB can be added.'})
        doc = None
        try:
            with transaction.atomic():
                AIWorkspace.objects.select_for_update().get(pk=workspace.pk)
                previous = AIWorkspaceDocument.objects.filter(workspace=workspace, name=name).order_by('-version').first()
                doc = AIWorkspaceDocument.objects.create(
                    workspace=workspace, file=SimpleUploadedFile(name, content, content_type=content_type), name=name,
                    version=previous.version + 1 if previous else 1, uploaded_by=request.user)
                process_document(doc)
                audit(request.user, 'create', workspace, {'document_id': doc.pk, 'version': doc.version,
                      'sha256': doc.sha256, 'status': doc.status, 'from_project_document': source.pk})
        except Exception:
            if doc and doc.file:
                doc.file.delete(save=False)
            raise
        return Response(document_payload(doc), status=201)


class AIEngineeringStandardView(APIView):
    """GET: the RADAI engineering standard (rulebook as AI-project instructions, and the deliverable map summary)."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from .ai_engineering_standard import standard_payload
        return Response(standard_payload())


# ---------------------------------------------------------------- engineering register (Phase 2)
def _register_access(request, workspace_id, write=False):
    """(workspace, project, can_edit) for the linked project's engineering register; read needs project access."""
    from apps.project_control.access import can_write_enterprise_project
    from apps.rbac.action_policy import module_action_allowed
    from .ai_workspace_views import workspace_for
    workspace, _role = workspace_for(request.user, workspace_id)
    project = linked_project(request.user, workspace)
    if not project:
        raise PermissionDenied('Link a RADAI project you can open to use its engineering register.')
    can_edit = bool(can_write_enterprise_project(request.user, project)
                    and module_action_allowed(request.user, 'project_control', 'update'))
    if write and not can_edit:
        raise PermissionDenied("You can view this register but not change it: it needs write access to the project "
                               "and Project Control.")
    return workspace, project, can_edit


def _register_audit(request, workspace, project, action, details):
    from .ai_workspace_views import audit
    audit(request.user, action, workspace, {'engineering_register': project.pk, **details})


class AIWorkspaceRegisterView(APIView):
    """GET the linked project's engineering register with progress; POST {action: 'seed'} creates it from the standard."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from apps.project_control.register_managers import with_manager_match
        from apps.project_control.register_service import attach_server_files, register_summary
        _workspace, project, can_edit = _register_access(request, workspace_id)
        data = attach_server_files(register_summary(project), project)
        data['info'] = with_manager_match(data['info'], project, request.user)
        return Response({**data, 'can_edit': can_edit,
                         'project': {'id': project.pk, 'name': ' '.join((project.name or '').split()), 'code': project.code}})

    def post(self, request, workspace_id):
        from apps.project_control.register_service import seed_from_standard
        workspace, project, _can_edit = _register_access(request, workspace_id, write=True)
        if request.data.get('action') != 'seed':
            raise ValidationError({'action': 'Use action "seed" to start the register from the RADAI standard.'})
        count = seed_from_standard(project, request.user)
        _register_audit(request, workspace, project, 'create', {'seeded_deliverables': count})
        return Response({'created': count}, status=201)


class AIWorkspaceRegisterImportView(APIView):
    """POST multipart file: import the project's R: 'Deliverables Register.xlsx' (rows matched by Doc ID)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, workspace_id):
        from apps.project_control.register_service import import_workbook
        workspace, project, _can_edit = _register_access(request, workspace_id, write=True)
        upload = request.FILES.get('file')
        if not upload:
            raise ValidationError({'file': 'Choose the Deliverables Register workbook.'})
        result = import_workbook(project, upload, request.user)
        _register_audit(request, workspace, project, 'update', {'imported_file': upload.name[:120],
                        'created': result['created'], 'updated': result['updated']})
        return Response(result)


class AIWorkspaceAdvisorView(APIView):
    """GET next best actions for the linked project: late / waiting / missing documents, where files belong,
    and a health score. Read access to the project is enough; nothing is changed."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from apps.project_control.recommendations import build
        _workspace, project, can_edit = _register_access(request, workspace_id)
        return Response({**build(project), 'can_edit': can_edit,
                         'project': {'id': project.pk, 'code': project.code, 'name': ' '.join((project.name or '').split())}})


class AIWorkspaceRegisterScheduleView(APIView):
    """Primavera P6 schedule (.xer) into the register, in two steps so a person decides what changes:
    POST multipart file -> proposed matches and date / status changes (nothing saved);
    POST {action: 'apply', file, rows: [{doc_id, planned_start, planned_finish, actual_issue, status}]} -> saved."""
    permission_classes = [IsAuthenticated]

    def post(self, request, workspace_id):
        from apps.project_control import register_xer
        workspace, project, _can_edit = _register_access(request, workspace_id, write=True)
        if request.data.get('action') == 'apply':
            result = register_xer.apply(project, request.data.get('rows'), request.user)
            _register_audit(request, workspace, project, 'update', {
                'schedule_file': str(request.data.get('file') or '')[:120], 'schedule_rows_updated': result['updated'],
                'changes': {doc: changes for doc, changes in list(result['changes'].items())[:50]}})
            return Response({'updated': result['updated'], 'unchanged': result['unchanged']})
        upload = request.FILES.get('file')
        if not upload:
            raise ValidationError({'file': 'Choose the Primavera P6 schedule (.xer).'})
        return Response(register_xer.preview(project, upload))


class AIWorkspaceRegisterManagersView(APIView):
    """GET the people who may be named as the register's Project Manager, for someone who can change the register."""
    permission_classes = [IsAuthenticated]

    def get(self, request, workspace_id):
        from apps.project_control.register_managers import MANAGER_POSITIONS, manager_options
        _workspace, project, _can_edit = _register_access(request, workspace_id, write=True)
        return Response({'results': manager_options(project, request.user), 'positions': list(MANAGER_POSITIONS)})


class AIWorkspaceRegisterRowView(APIView):
    """PATCH one deliverable (status, rev, dates, responsible, remarks), or 'info' for the KOM date and PM."""
    permission_classes = [IsAuthenticated]

    def patch(self, request, workspace_id, doc_id):
        from apps.project_control.register_service import attach_server_files, register_summary, update_info, update_row
        workspace, project, _can_edit = _register_access(request, workspace_id, write=True)
        if doc_id == 'info':
            from apps.project_control.register_managers import with_manager_match
            changed = update_info(project, request.data, request.user)
            _register_audit(request, workspace, project, 'update', {
                'register_info': sorted(request.data)[:5], **({'project_manager': changed} if changed else {})})
            return Response(with_manager_match(register_summary(project)['info'], project, request.user))
        row, changes = update_row(project, doc_id.upper()[:20], request.data, request.user)
        if changes:
            _register_audit(request, workspace, project, 'update', {'doc_id': row.doc_id, 'changes': changes})
        data = attach_server_files(register_summary(project), project)
        return Response({'row': next(r for r in data['rows'] if r['doc_id'] == row.doc_id), 'summary': data['summary']})
