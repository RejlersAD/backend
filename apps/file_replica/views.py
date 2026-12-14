import hashlib
import logging
import mimetypes
import re
import secrets
import uuid
from datetime import timedelta

from django.db import models, transaction
from django.db.models import F, Max, Q
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.utils.dateparse import parse_datetime
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action, api_view, authentication_classes, permission_classes
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.project_models import Project
from apps.project_control.access import can_write_enterprise_project
from .models import ReplicaEntry, ReplicaExtraction, ReplicaScan, ReplicaScope, ReplicaSource, ReplicaVersion
from .paths import config_hash, included, included_entries_query, normalize_path, path_key
from . import departments, managed
from .models import ReplicaAccessGrant, ReplicaChange, ReplicaJob
from .permissions import (ReplicaAdminPermission, action_allowed, can_edit_scope, can_upload_scope, is_replica_admin,
                          visible_entries, visible_scopes)
from .serializers import (ChangeSerializer, EntrySerializer, ExtractionSerializer, GrantSerializer, JobSerializer,
                          InventorySerializer, ScopeSerializer, SourceSerializer, VersionSerializer)

logger = logging.getLogger(__name__)


class ReplicaPagination(PageNumberPagination):
    page_size = 100


def valid_uuid(value):
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError('A valid record ID is required.')


def valid_project_id(value):
    try:
        number = int(value)
        if number < 1:
            raise ValueError
        return number
    except (ValueError, TypeError):
        raise ValidationError('A valid project ID is required.')


def require_action(user, action_name, request=None):
    if request is not None and getattr(request, 'replica_team_access', False):
        return  # a project team member in their own project's managed folder (see TeamFolderMixin)
    if not action_allowed(user, action_name):
        raise PermissionDenied(f'Project Control {action_name} permission is required.')


class SourceViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                    mixins.UpdateModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated, ReplicaAdminPermission]
    serializer_class = SourceSerializer
    queryset = ReplicaSource.objects.all()
    pagination_class = ReplicaPagination

    def update(self, request, *args, **kwargs):
        with transaction.atomic():
            source = get_object_or_404(self.get_queryset().select_for_update(), pk=kwargs['pk'])
            self.check_object_permissions(request, source)
            before = config_hash(source)
            serializer = self.get_serializer(source, data=request.data, partial=kwargs.get('partial', False))
            serializer.is_valid(raise_exception=True)
            serializer.save()
            if source.active_run and before != config_hash(source):
                ReplicaScan.objects.filter(pk=source.active_run, status='running').update(
                    status='failed', error='Source configuration changed; start a new scan.', completed_at=timezone.now(),
                )
                source.active_run = None
                source.last_error = 'Source configuration changed; waiting for a new scan.'
                source.save(update_fields=['active_run', 'last_error'])
        return Response(self.get_serializer(source).data)

    @action(detail=True, methods=['post'], url_path='rotate-token')
    def rotate_token(self, request, pk=None):
        token = secrets.token_urlsafe(48)
        with transaction.atomic():
            source = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
            self.check_object_permissions(request, source)
            source.token_hash = hashlib.sha256(token.encode()).hexdigest()
            source.save(update_fields=['token_hash'])
        response = Response({'token': token})
        response['Cache-Control'] = 'no-store'
        return response

    @action(detail=True, methods=['get'])
    def scans(self, request, pk=None):
        source = self.get_object()
        return Response(list(source.scans.values('id', 'status', 'started_at', 'completed_at', 'error')[:30]))


class TeamFolderMixin:
    """Project team members use their own project's RADAI-managed folder (browse, download, upload, and the changes
    their folder role allows) without module-wide RBAC grants. Only for the actions in team_actions, and only when
    every folder the request touches is a managed project folder they reach as owner or active team member; the
    folder-role checks in each action still apply. Everything else keeps the module grants."""
    team_actions = frozenset()

    def _team_scopes(self, request):
        return []

    def module_grant_waived(self, request):
        from .permissions import reaches_as_team_member
        waived = False
        if getattr(self, 'action', None) in self.team_actions:
            try:
                scopes = self._team_scopes(request)
            except (ValidationError, ValueError):
                scopes = []
            waived = bool(scopes) and all(reaches_as_team_member(request.user, scope) for scope in scopes)
        request.replica_team_access = waived
        return waived

    def check_permissions(self, request):
        # Decide team access here too, so the view's own grant checks agree whether or not the RBAC route guard
        # (which asks module_grant_waived first) wraps this view.
        if not hasattr(request, 'replica_team_access'):
            self.module_grant_waived(request)
        super().check_permissions(request)


def _scope_by_id(value):
    from .models import ReplicaScope
    return list(ReplicaScope.objects.select_related('source', 'project').filter(pk=valid_uuid(value))) if value else []


class ScopeViewSet(TeamFolderMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.UpdateModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = ScopeSerializer
    pagination_class = ReplicaPagination
    http_method_names = ['get', 'patch', 'post', 'delete', 'head', 'options']  # post/delete: access, setup actions only
    permission_action = None  # set per @action where the RBAC route guard needs it (e.g. placement = read)
    team_actions = frozenset({'list', 'retrieve', 'placement', 'departments'})

    def _team_scopes(self, request):
        from .models import ReplicaScope
        if self.kwargs.get('pk'):
            return _scope_by_id(self.kwargs['pk'])
        if request.query_params.get('purpose') == 'projects' and request.query_params.get('project'):
            return list(ReplicaScope.objects.select_related('source', 'project').filter(
                project_id=valid_project_id(request.query_params['project']), source__mode='managed',
                source__purpose='projects'))
        return []

    def get_queryset(self):
        require_action(self.request.user, 'read', self.request)
        qs = visible_scopes(self.request.user)
        purpose = self.request.query_params.get('purpose')
        if purpose in ('projects', 'standard'):
            qs = qs.filter(source__mode='managed', source__purpose=purpose)
        elif purpose == 'server':
            qs = qs.exclude(source__mode='managed')
        for key in ['source', 'project']:
            if self.request.query_params.get(key):
                validator = valid_project_id if key == 'project' else valid_uuid
                qs = qs.filter(**{key + '_id': validator(self.request.query_params[key])})
        if self.action == 'list' and purpose == 'projects' and not self.request.query_params.get('project'):
            # Project Files lists only projects created in RADAI (see listing.py); asking for one project by id
            # (a linked RAD Intelligence project) still finds its folder.
            from .listing import is_listed
            hidden = [scope.pk for scope in qs.select_related('project') if scope.project and not is_listed(scope.project)]
            qs = qs.exclude(pk__in=hidden)
        return qs

    def perform_update(self, serializer):
        if not is_replica_admin(self.request.user):
            raise PermissionDenied('Only a replica administrator can publish folder access or change project mappings.')
        serializer.save()

    @action(detail=True, methods=['get', 'post'])
    def access(self, request, pk=None):
        """Who, besides administrators and project members, can view or edit this managed folder."""
        scope = self.get_object()
        if not is_replica_admin(request.user):
            raise PermissionDenied('Only an administrator can manage folder access.')
        if scope.source.mode != 'managed' or scope.source.purpose != 'projects':
            raise ValidationError('Access can be granted only on RADAI-managed project folders.')
        if request.method == 'POST':
            from django.contrib.auth import get_user_model
            user = get_object_or_404(get_user_model(), pk=valid_project_id(request.data.get('user')), is_active=True)
            role = request.data.get('role', 'viewer')
            if role not in dict(ReplicaAccessGrant.ROLE_CHOICES):
                raise ValidationError('Role must be viewer, contributor or editor.')
            grant, created = ReplicaAccessGrant.objects.update_or_create(
                scope=scope, user=user, defaults={'role': role, 'granted_by': request.user})
            ReplicaChange.objects.create(scope=scope, actor=request.user, action='grant', path=scope.relative_path,
                                         detail={'user': user.pk, 'email': user.email, 'role': role})
            return Response(GrantSerializer(grant).data, status=201 if created else 200)
        return Response(GrantSerializer(scope.grants.select_related('user', 'granted_by'), many=True).data)

    @action(detail=True, methods=['delete'], url_path=r'access/(?P<user_id>[0-9]+)')
    def revoke(self, request, pk=None, user_id=None):
        scope = self.get_object()
        if not is_replica_admin(request.user):
            raise PermissionDenied('Only an administrator can manage folder access.')
        grant = get_object_or_404(scope.grants.select_related('user'), user_id=int(user_id))
        email = grant.user.email
        grant.delete()
        ReplicaChange.objects.create(scope=scope, actor=request.user, action='revoke', path=scope.relative_path,
                                     detail={'user': int(user_id), 'email': email})
        return Response(status=204)

    @action(detail=True, methods=['post'], permission_action='read')  # advice only: changes nothing
    def placement(self, request, pk=None):
        """Folder advice for files about to be uploaded: POST {names: [...]} -> {name: suggestion or null}."""
        scope = self.get_object()
        if scope.source.mode != 'managed' or scope.source.purpose != 'projects':
            return Response({'suggestions': {}})
        names = request.data.get('names')
        if not isinstance(names, list) or len(names) > 50 or not all(isinstance(n, str) and n for n in names):
            raise ValidationError({'names': 'Give up to 50 file names.'})
        from .placement import suggest_many
        code = managed.BAD_NAME_CHARS.sub('-', (scope.project.code or '').strip()) if scope.project_id else ''
        return Response({'suggestions': suggest_many(scope, [n[:255] for n in names], code)})

    @action(detail=True, methods=['get', 'post'])
    def departments(self, request, pk=None):
        """The project's departments; POST {departments: [names]} adds or removes their folders (see departments.py)."""
        scope = self.get_object()
        if scope.source.mode != 'managed' or scope.source.purpose != 'projects' or not scope.project_id:
            raise ValidationError('Departments apply only to RADAI-managed project folders.')
        if not departments.can_choose(request.user, scope):
            raise PermissionDenied('The project owner, its project manager, a folder editor or an administrator chooses the departments.')
        if request.method == 'POST':
            return Response(departments.change(scope, request.data.get('departments'), request.user))
        return Response({'departments': departments.state(scope)})

    @action(detail=True, methods=['get'])
    def audit(self, request, pk=None):
        scope = self.get_object()
        if not (is_replica_admin(request.user) or can_edit_scope(request.user, scope)):
            raise PermissionDenied('The change history is available to administrators and editors.')
        return Response(ChangeSerializer(scope.changes.select_related('actor')[:200], many=True).data)

    @action(detail=True, methods=['post'])
    def setup(self, request, pk=None):
        """Add whatever is missing from the Project Setup Standard (never overwrites or deletes)."""
        scope = self.get_object()
        if not is_replica_admin(request.user):
            raise PermissionDenied('Only an administrator can run project setup.')
        if scope.source.purpose != 'projects' or not scope.project:
            raise ValidationError('Setup runs only on RADAI-managed project folders.')
        result = managed.setup_project(scope.project, request.user)
        return Response(result, status=200 if result['status'] == 'completed' else 409)


class EntryViewSet(TeamFolderMixin, viewsets.ReadOnlyModelViewSet):
    permission_classes = [IsAuthenticated]
    permission_action = None  # set per @action where the RBAC route guard needs it (e.g. chat = update)
    serializer_class = EntrySerializer
    pagination_class = ReplicaPagination
    team_actions = frozenset({'list', 'retrieve', 'folder', 'upload', 'rename', 'move', 'trash', 'restore',
                              'restore_version', 'versions', 'download', 'chat'})

    def _team_scopes(self, request):
        from .models import ReplicaEntry
        if self.kwargs.get('pk'):
            entry = ReplicaEntry.objects.select_related('scope__source', 'scope__project').filter(
                pk=valid_uuid(self.kwargs['pk'])).first()
            return [entry.scope] if entry else []
        if request.method == 'POST':
            return _scope_by_id(request.data.get('scope'))
        return _scope_by_id(request.query_params.get('scope'))

    def get_queryset(self):
        require_action(self.request.user, 'read', self.request)
        qs = visible_entries(self.request.user)
        if self.request.query_params.get('trash') == '1' or self.action == 'restore':
            qs = qs.filter(deleted_at__isnull=False)
        else:
            qs = qs.filter(deleted_at__isnull=True)
        for key in ['source', 'scope']:
            if self.request.query_params.get(key):
                qs = qs.filter(**{key + '_id': valid_uuid(self.request.query_params[key])})
        if self.request.query_params.get('project'):
            qs = qs.filter(scope__project_id=valid_project_id(self.request.query_params['project']))
        if self.request.query_params.get('use_in_chat') == '1':
            qs = qs.filter(use_in_chat=True, is_directory=False)
        search = self.request.query_params.get('search', '').strip()[:200]
        if search:
            # Only current extracted content contributes to search results.
            qs = qs.filter(Q(name__icontains=search) | Q(relative_path__icontains=search) |
                           Q(extractions__version_id=F('current_version_id'), extractions__sections__icontains=search,
                             status='available')).distinct()
        elif 'parent_path' in self.request.query_params and self.action == 'list':
            qs = qs.filter(parent_path__iexact=normalize_path(self.request.query_params['parent_path'], allow_empty=True))
        return qs

    # ---- changes to RADAI-managed folders (administrators everywhere; editors where granted)

    def _editable_entry(self):
        entry = self.get_object()
        if not can_edit_scope(self.request.user, entry.scope):
            raise PermissionDenied('You can only change files in RADAI-managed folders you are an editor of.')
        return entry

    @action(detail=True, methods=['post'], permission_action='update')
    def chat(self, request, pk=None):
        """Pin a file for RAD Intelligence chat (project knowledge), or unpin it: POST {use_in_chat: true|false}."""
        entry = self.get_object()
        if entry.is_directory or entry.scope.source.mode != 'managed':
            raise ValidationError('Only files in RADAI-managed project folders can be used in chat.')
        if not can_upload_scope(request.user, entry.scope):
            raise PermissionDenied('Contributors and editors of this project folder choose what chat uses.')
        value = request.data.get('use_in_chat')
        if not isinstance(value, bool):
            raise ValidationError({'use_in_chat': 'true or false.'})
        if entry.use_in_chat != value:
            entry.use_in_chat = value
            entry.save(update_fields=['use_in_chat'])
            ReplicaChange.objects.create(scope=entry.scope, entry=entry, actor=request.user,
                                         action='chat_pin' if value else 'chat_unpin', path=entry.relative_path, detail={})
            if value:
                from .content import schedule_index
                schedule_index(entry)
        return Response(EntrySerializer(entry).data)

    def _uploadable_scope(self):
        scope = get_object_or_404(visible_scopes(self.request.user), pk=valid_uuid(self.request.data.get('scope')))
        if not can_upload_scope(self.request.user, scope):
            raise PermissionDenied('You can view these files but not add to them. Ask an administrator for upload access.')
        return scope

    def _parent(self, scope):
        parent = normalize_path(self.request.data.get('parent_path') or scope.relative_path)
        entry = managed.get_entry(scope, parent)
        if not entry or not entry.is_directory:
            raise ValidationError('The folder no longer exists.')
        return parent

    @action(detail=False, methods=['post'])
    def folder(self, request):
        scope = self._uploadable_scope()
        parent = self._parent(scope)
        name = managed._clean_name(request.data.get('name'))
        if managed.get_entry(scope, f'{parent}/{name}'):
            raise ValidationError('Something with that name already exists here.')
        entry, _ = managed.ensure_folder(scope, f'{parent}/{name}', request.user)
        return Response(EntrySerializer(entry).data, status=201)

    @action(detail=False, methods=['post'])
    def upload(self, request):
        """Upload up to 50 files; a file with the same name becomes a new version."""
        scope = self._uploadable_scope()
        parent = self._parent(scope)
        files = request.FILES.getlist('file')
        if not files:
            raise ValidationError('Choose at least one file.')
        results = []
        for upload in files[:50]:
            name = managed._clean_name(re.split(r'[\\/]', upload.name)[-1])
            entry, created = managed.put_file(scope, f'{parent}/{name}', upload, request.user)
            entry.refresh_from_db()
            results.append({**EntrySerializer(entry).data, 'created': created})
        return Response(results, status=201)

    @action(detail=True, methods=['post'])
    def rename(self, request, pk=None):
        entry = managed.rename(self._editable_entry(), request.data.get('name'), request.user)
        return Response(EntrySerializer(entry).data)

    @action(detail=True, methods=['post'])
    def move(self, request, pk=None):
        entry = managed.move(self._editable_entry(), request.data.get('parent_path') or '', request.user)
        return Response(EntrySerializer(entry).data)

    @action(detail=True, methods=['post'], url_path='delete')
    def trash(self, request, pk=None):
        return Response({'deleted': managed.trash(self._editable_entry(), request.user)})

    @action(detail=True, methods=['post'])
    def restore(self, request, pk=None):
        return Response({'restored': managed.restore(self._editable_entry(), request.user)})

    @action(detail=True, methods=['post'], url_path='restore-version')
    def restore_version(self, request, pk=None):
        entry = self._editable_entry()
        version = get_object_or_404(entry.versions, pk=valid_uuid(request.data.get('version')))
        return Response(EntrySerializer(managed.restore_version(entry, version, request.user)).data)

    @action(detail=True, methods=['get'])
    def versions(self, request, pk=None):
        return Response(VersionSerializer(self.get_object().versions.all()[:100], many=True).data)

    @action(detail=True, methods=['get'])
    def download(self, request, pk=None):
        require_action(request.user, 'export', request)
        entry = self.get_object()
        if entry.is_directory:
            raise ValidationError('Select a file to download.')
        if request.query_params.get('version'):
            version = get_object_or_404(entry.versions, pk=valid_uuid(request.query_params['version']))
        else:
            version = entry.current_version
            if entry.status not in ('available', 'missing'):
                return Response({'detail': 'The current file has not finished synchronizing.'}, status=409)
        if not version:
            return Response({'detail': 'This file is indexed only; enable mirror mode and synchronize its folder.'}, status=409)
        safe_inline = entry.content_type in {'application/pdf', 'image/png', 'image/jpeg', 'image/gif', 'image/webp', 'text/plain'}
        inline = request.query_params.get('inline') == '1' and safe_inline
        try:
            response = FileResponse(version.file.open('rb'), as_attachment=not inline, filename=entry.name,
                                    content_type=entry.content_type if safe_inline else 'application/octet-stream')
        except (OSError, ValueError):
            return Response({'detail': 'Replica storage is temporarily unavailable.'}, status=503)
        response['Cache-Control'] = 'private, no-store'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Content-Security-Policy'] = "sandbox; default-src 'none'"
        return response

    @action(detail=True, methods=['get'])
    def extractions(self, request, pk=None):
        rows = self.get_object().extractions.select_related('entry', 'version').all()[:50]
        return Response(ExtractionSerializer(rows, many=True).data)

    @action(detail=True, methods=['post'])
    def extract(self, request, pk=None):
        require_action(request.user, 'create')
        entry = self.get_object()
        if not is_replica_admin(request.user) and not can_write_enterprise_project(request.user, entry.scope.project):
            raise PermissionDenied('Project write access is required to extract information.')
        if entry.is_directory or not entry.current_version or entry.status != 'available':
            return Response({'detail': 'Synchronize the current file before extracting information.'}, status=409)
        from .extraction import extract_content
        result = ReplicaExtraction(entry=entry, version=entry.current_version, requested_by=request.user)
        try:
            with entry.current_version.file.open('rb') as content:
                payload = extract_content(content, entry.name)
            result.sections = payload['sections']
            result.suggestions = payload['suggestions']
            result.warnings = payload.get('warnings', [])
        except ValueError as exc:
            result.status = 'failed'
            result.error = str(exc)[:2000]
        except Exception:
            logger.exception('Replica extraction failed for entry %s', entry.id)
            result.status = 'failed'
            result.error = 'The document could not be read. Check its format and storage availability.'
        result.save()
        entry.refresh_from_db()
        result.entry = entry
        return Response(ExtractionSerializer(result).data, status=201)


class ExtractionViewSet(viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated]
    serializer_class = ExtractionSerializer

    def get_queryset(self):
        require_action(self.request.user, 'read')
        return ReplicaExtraction.objects.filter(entry__in=visible_entries(self.request.user)).select_related('entry__scope__project', 'version')

    @action(detail=True, methods=['post'])
    def review(self, request, pk=None):
        require_action(request.user, 'update')
        extraction = self.get_object()
        entry = extraction.entry
        if not is_replica_admin(request.user) and not can_write_enterprise_project(request.user, entry.scope.project):
            raise PermissionDenied('Project write access is required to review extracted information.')
        review_status = request.data.get('status')
        notes = request.data.get('notes', '')
        if review_status not in ('accepted', 'rejected') or not isinstance(notes, str) or len(notes) > 5000:
            raise ValidationError('Choose accepted or rejected and provide at most 5000 characters of notes.')
        with transaction.atomic():
            entry = ReplicaEntry.objects.select_for_update().get(pk=entry.pk)
            extraction = ReplicaExtraction.objects.select_for_update().get(pk=extraction.pk)
            if extraction.status != 'pending_review':
                return Response({'detail': 'This extraction has already been reviewed or failed.'}, status=409)
            if review_status == 'accepted' and (entry.current_version_id != extraction.version_id or entry.status != 'available'):
                return Response({'detail': 'The source changed. Extract and review its current version.'}, status=409)
            extraction.status = review_status
            extraction.review_notes = notes
            extraction.reviewed_by = request.user
            extraction.reviewed_at = timezone.now()
            extraction.save(update_fields=['status', 'review_notes', 'reviewed_by', 'reviewed_at'])
        return Response(ExtractionSerializer(extraction).data)


def agent_source(request, allow_disabled=False, locked=False):
    source_id = request.headers.get('X-Replica-Source', '')
    authorization = request.headers.get('Authorization', '')
    try:
        queryset = ReplicaSource.objects.select_for_update() if locked else ReplicaSource.objects.all()
        source = queryset.get(pk=uuid.UUID(source_id))
    except (ValueError, ReplicaSource.DoesNotExist):
        raise AuthenticationFailed('Invalid connector credentials.')
    scheme, _, token = authorization.partition(' ')
    digest = hashlib.sha256(token.encode()).hexdigest()
    if scheme.lower() != 'bearer' or not token or not source.token_hash or not constant_time_compare(digest, source.token_hash):
        raise AuthenticationFailed('Invalid connector credentials.')
    if not source.enabled and not allow_disabled:
        raise PermissionDenied('This replica source is disabled.')
    return source


def active_scan(source, scan_id):
    scan = get_object_or_404(ReplicaScan.objects.select_for_update(), pk=valid_uuid(scan_id), source=source)
    if scan.status != 'running' or source.active_run != scan.id:
        raise ValidationError('This scan is no longer active. Start a new scan.')
    if scan.config_hash != config_hash(source):
        raise ValidationError('Source configuration changed. Start a new scan with the current configuration.')
    return scan


def touch(source, scan=None):
    now = timezone.now()
    ReplicaSource.objects.filter(pk=source.pk).update(last_heartbeat=now)
    if scan:
        ReplicaScan.objects.filter(pk=scan.pk).update(updated_at=now)


@api_view(['GET'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_config(request):
    source = agent_source(request, allow_disabled=True)
    touch(source)
    response = Response({key: getattr(source, key) for key in (
        'id', 'name', 'root_path', 'included_paths', 'excluded_paths', 'mode', 'max_file_size_mb', 'interval_seconds', 'enabled',
    )})
    response['Cache-Control'] = 'no-store'
    return response


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_start(request):
    source = agent_source(request)
    run_id = valid_uuid(request.data.get('run_id'))
    with transaction.atomic():
        source = agent_source(request, locked=True)
        existing = ReplicaScan.objects.filter(pk=run_id).first()
        if existing:
            if existing.source_id != source.id:
                raise ValidationError('Run ID is already in use.')
            return Response({'id': existing.id, 'status': existing.status})
        if source.active_run:
            previous = ReplicaScan.objects.filter(pk=source.active_run, status='running').first()
            if previous and previous.updated_at > timezone.now() - timedelta(minutes=30):
                return Response({'detail': 'Another scan is active for this source.'}, status=409)
            if previous:
                previous.status, previous.error, previous.completed_at = 'failed', 'Connector stopped before completion.', timezone.now()
                previous.save(update_fields=['status', 'error', 'completed_at'])
        scan = ReplicaScan.objects.create(id=run_id, source=source, config_hash=config_hash(source))
        source.active_run, source.last_heartbeat, source.last_error = scan.id, timezone.now(), ''
        source.save(update_fields=['active_run', 'last_heartbeat', 'last_error'])
    return Response({'id': scan.id, 'status': scan.status}, status=201)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_heartbeat(request, scan_id):
    """Keep a real running scan online while a slow share read is in progress."""
    with transaction.atomic():
        source = agent_source(request, locked=True)
        scan = active_scan(source, scan_id)
        touch(source, scan)
    return Response({'id': scan.id, 'status': scan.status})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_inventory(request, scan_id):
    source = agent_source(request)
    rows = request.data.get('entries')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise ValidationError('Send between 1 and 200 entries per batch.')
    serializer = InventorySerializer(data=rows, many=True)
    serializer.is_valid(raise_exception=True)
    output = []
    with transaction.atomic():
        source = agent_source(request, locked=True)
        scan = active_scan(source, scan_id)
        records = serializer.validated_data
        keys = [path_key(data['relative_path']) for data in records]
        if len(set(keys)) != len(keys):
            raise ValidationError('Send each source path only once in a batch.')
        existing = {entry.path_key: entry for entry in source.entries.filter(path_key__in=keys).select_related('current_version')}
        scopes = {}
        create_entries, update_entries = [], []
        batch_time = timezone.now()
        previous_error = scan.error
        for data in records:
            path = data['relative_path']
            if not included(source, path) or (not source.included_paths and not data['is_directory']):
                raise ValidationError('An entry is outside the configured folder scope.')
            folder = path.split('/')[0]
            folder_key = path_key(folder)
            if folder_key not in scopes:
                scope, created = ReplicaScope.objects.get_or_create(source=source, path_key=folder_key, defaults={'relative_path': folder})
                if created:
                    match = re.match(r'^(\d+)(?:[\s_-]|$)', folder)
                    if match:
                        scope.project = Project.objects.filter(code=match.group(1), is_deleted=False).first()
                        scope.save(update_fields=['project'])
                scopes[folder_key] = scope
            scope = scopes[folder_key]
            entry_key = path_key(path)
            entry = existing.get(entry_key)
            if entry is None:
                entry = ReplicaEntry(source=source, scope=scope, path_key=entry_key)
                create_entries.append(entry)
            else:
                update_entries.append(entry)
            previous_version = entry.current_version
            for key, value in data.items():
                setattr(entry, key, value)
            entry.normalized_path = path.casefold()
            entry.content_type = 'inode/directory' if entry.is_directory else mimetypes.guess_type(entry.name)[0] or 'application/octet-stream'
            entry.last_seen_scan, entry.last_seen_at = scan, batch_time
            same_content = bool(previous_version and not entry.is_directory and (
                (entry.checksum and previous_version.checksum == entry.checksum) or
                (not entry.checksum and previous_version.size_bytes == entry.size_bytes and previous_version.modified_at == entry.modified_at)
            ))
            if entry.error:
                entry.status = 'failed'
                scan.error = 'One or more source entries could not be read.'
            elif entry.is_directory:
                entry.status = 'indexed'
            elif same_content:
                entry.status = 'available'
            elif source.mode == 'mirror':
                entry.status = 'pending'
            else:
                entry.status = 'indexed'
            upload_required = entry.status == 'pending'
            if upload_required and (not entry.checksum or entry.size_bytes > source.max_file_size_mb * 1024 * 1024):
                entry.status, entry.error = 'failed', 'Missing checksum or file exceeds the configured size limit.'
                scan.error = 'One or more files could not be synchronized.'
                upload_required = False
            output.append({'id': entry.id, 'relative_path': path, 'upload_required': upload_required, 'status': entry.status})
        ReplicaEntry.objects.bulk_create(create_entries, batch_size=200)
        ReplicaEntry.objects.bulk_update(update_entries, [
            'relative_path', 'normalized_path', 'parent_path', 'name', 'is_directory', 'size_bytes',
            'modified_at', 'checksum', 'content_type', 'error', 'status', 'last_seen_scan', 'last_seen_at',
        ], batch_size=200)
        if scan.error != previous_error:
            scan.save(update_fields=['error'])
        touch(source, scan)
    return Response({'entries': output})


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_content(request, entry_id):
    source = agent_source(request)
    content = request.FILES.get('file')
    checksum = request.data.get('checksum', '')
    if not content or not isinstance(checksum, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', checksum):
        raise ValidationError('Provide a file and its SHA-256 checksum.')
    try:
        modified_at = parse_datetime(request.data.get('modified_at', ''))
    except (ValueError, TypeError):
        modified_at = None
    if modified_at is None or timezone.is_naive(modified_at):
        raise ValidationError('Provide the inventory modification time with its timezone.')
    if content.size > source.max_file_size_mb * 1024 * 1024:
        raise ValidationError('The file exceeds the configured size limit.')
    digest = hashlib.sha256()
    for chunk in content.chunks():
        digest.update(chunk)
    if digest.hexdigest() != checksum.lower():
        raise ValidationError('File checksum does not match the uploaded contents.')
    content.seek(0)
    with transaction.atomic():
        source = agent_source(request, locked=True)
        scan = active_scan(source, request.data.get('scan_id'))
        entry = get_object_or_404(ReplicaEntry.objects.select_for_update(), pk=entry_id, source=source, last_seen_scan=scan)
        if not included(source, entry.relative_path) or source.mode != 'mirror' or entry.is_directory:
            raise PermissionDenied('File content is outside this source replication scope.')
        if entry.checksum != checksum.lower() or entry.size_bytes != content.size or entry.modified_at != modified_at:
            raise ValidationError('File changed after inventory. Rescan it before uploading.')
        if entry.current_version and entry.current_version.checksum == checksum.lower():
            entry.status, entry.error = 'available', ''
            entry.save(update_fields=['status', 'error'])
            touch(source, scan)
            return Response({'id': entry.id, 'version': entry.current_version_id, 'status': 'available'})
        number = (entry.versions.aggregate(last=Max('number'))['last'] or 0) + 1
        version = ReplicaVersion(entry=entry, number=number, checksum=checksum.lower(), size_bytes=content.size, modified_at=entry.modified_at)
        version.file.save('content', content, save=False)
        try:
            version.save()
            entry.current_version, entry.status, entry.error = version, 'available', ''
            entry.save(update_fields=['current_version', 'status', 'error'])
        except Exception:
            version.file.delete(save=False)
            raise
        touch(source, scan)
    return Response({'id': entry.id, 'version': version.id, 'status': 'available'}, status=201)


@api_view(['POST'])
@authentication_classes([])
@permission_classes([AllowAny])
def agent_complete(request, scan_id):
    source = agent_source(request)
    if not isinstance(request.data.get('success'), bool):
        raise ValidationError('Provide an explicit boolean scan success value.')
    with transaction.atomic():
        source = agent_source(request, locked=True)
        scan = get_object_or_404(ReplicaScan.objects.select_for_update(), pk=scan_id, source=source)
        if scan.status != 'running':
            return Response({'id': scan.id, 'status': scan.status})
        if source.active_run != scan.id:
            raise ValidationError('This scan is no longer active.')
        complete = request.data['success'] and not scan.error and scan.config_hash == config_hash(source)
        if source.entries.filter(last_seen_scan=scan, status__in=['pending', 'failed']).exists():
            complete = False
        now = timezone.now()
        scan.status = 'completed' if complete else 'failed'
        scan.completed_at = now
        scan.error = '' if complete else str(request.data.get('error') or scan.error or 'Scan incomplete or configuration changed.')[:2000]
        scan.save(update_fields=['status', 'completed_at', 'error'])
        if complete:
            # Only entries within THIS scan's configured scope can become missing.
            candidates = source.entries.exclude(last_seen_scan=scan).exclude(status='missing')
            candidates.filter(included_entries_query(source)).update(status='missing')
            source.last_success_at = now
        source.active_run, source.last_heartbeat, source.last_error = None, now, scan.error
        source.save(update_fields=['active_run', 'last_heartbeat', 'last_success_at', 'last_error'])
    return Response({'id': scan.id, 'status': scan.status})


@api_view(['GET'])
@permission_classes([IsAuthenticated, ReplicaAdminPermission])
def managed_overview(request):
    """Administrators: the standard, and every enterprise project with its managed folder state."""
    std = managed.standard_scope()
    folders = managed.standard_folders(std) if std else None
    scopes = {s.project_id: s for s in ReplicaScope.objects.filter(source__mode='managed', source__purpose='projects')
              .exclude(project=None)}
    grant_counts = {row['scope']: row['n'] for row in ReplicaAccessGrant.objects.filter(scope__in=list(scopes.values()))
                    .values('scope').annotate(n=models.Count('id'))}
    from .listing import hidden_reason
    include_hidden = request.query_params.get('include_hidden') == '1'
    rows, hidden_count = [], 0
    for project in Project.objects.filter(is_deleted=False).order_by('code'):
        reason = hidden_reason(project)
        if reason:
            hidden_count += 1
            if not include_hidden:
                continue
        scope = scopes.get(project.pk)
        rows.append({
            'hidden': bool(reason), 'hidden_reason': reason,
            'project': project.pk, 'code': project.code, 'name': project.name, 'status': project.status,
            'scope': str(scope.pk) if scope else None, 'folder': scope.relative_path if scope else '',
            'setup_status': scope.setup_status if scope else '', 'setup_detail': scope.setup_detail if scope else {},
            'setup_completed_at': scope.setup_completed_at if scope else None,
            'grants': grant_counts.get(scope.pk, 0) if scope else 0,
        })
    return Response({
        'standard': {'scope': str(std.pk) if std else None, 'folder_count': len(folders or []),
                     'ready': bool(folders), 'root': std.relative_path if std else ''},
        'projects': rows, 'hidden_count': hidden_count,
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, ReplicaAdminPermission])
def managed_project_visibility(request, project_id):
    """Administrators: hide a project from Project Files, or show one (POST {hidden: true|false}). Nothing is deleted."""
    from .listing import set_hidden
    project = get_object_or_404(Project, pk=project_id, is_deleted=False)
    hidden = request.data.get('hidden')
    if not isinstance(hidden, bool):
        raise ValidationError({'hidden': 'true or false.'})
    reason = set_hidden(project, hidden)
    scope = managed.project_scope(project)
    if scope:
        ReplicaChange.objects.create(scope=scope, actor=request.user, action='hide' if hidden else 'show',
                                     path=scope.relative_path, detail={'project': project.pk})
    return Response({'project': project.pk, 'hidden': bool(reason), 'hidden_reason': reason})


@api_view(['POST'])
@permission_classes([IsAuthenticated, ReplicaAdminPermission])
def managed_setup_project(request, project_id):
    """Set up (or complete) one project's folder from the standard, optionally for chosen departments only."""
    project = get_object_or_404(Project, pk=project_id, is_deleted=False)
    if request.data.get('departments') is not None:
        known = departments.names(departments.standard())
        departments.save_choice(project, departments.validate(request.data['departments'], known), known)
    result = managed.setup_project(project, request.user)
    return Response(result, status=200 if result['status'] == 'completed' else 409)


class DepartmentCatalogueView(APIView):
    """The standard's departments, offered to anyone signed in who is creating a project (names and folder counts)."""
    permission_classes = [IsAuthenticated]

    def module_grant_waived(self, request):
        return True

    def get(self, request):
        return Response(departments.catalogue())


class JobViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    """Background actions on managed project folders (e.g. build a draft line list from the P&IDs)."""
    permission_classes = [IsAuthenticated]
    pagination_class = ReplicaPagination

    @staticmethod
    def _save_chat_attachments(user, scope, names, conversation_id, folder, extensions=('.pdf',)):
        """Copy the person's own attachments of one RAD Intelligence chat into a project folder."""
        from apps.core.ai_workspace_models import AIWorkspaceAttachment
        if not isinstance(names, list) or len(names) > 20 or not all(isinstance(v, str) for v in names) or not conversation_id:
            raise ValidationError({'params': 'attachments must be up to 20 file names from this chat.'})
        rows = list(AIWorkspaceAttachment.objects.filter(conversation_id=valid_project_id(conversation_id), user=user,
                                                         name__in=names))
        found = {row.name for row in rows}
        missing = [name for name in names if name not in found]
        if missing:
            raise ValidationError({'params': f'Not attached to this chat by you: {", ".join(missing)}.'})
        unread = [row.name for row in rows if not row.name.lower().endswith(tuple(extensions))]
        if unread:
            raise ValidationError({'params': f'Use {", ".join(extensions)} files; cannot read {", ".join(unread)}.'})
        saved = []
        for row in rows:
            with row.file.open('rb') as handle:
                managed.put_file(scope, f'{folder}/{managed._clean_name(row.name)}', handle.read(), user)
            saved.append(row.name)
        return saved

    def get_queryset(self):
        from .automation import mark_stale
        require_action(self.request.user, 'read')
        qs = ReplicaJob.objects.filter(scope__in=visible_scopes(self.request.user)).select_related('requested_by')
        if self.request.query_params.get('scope'):
            qs = qs.filter(scope_id=valid_uuid(self.request.query_params['scope']))
        mark_stale(qs)
        return qs

    def get_serializer_class(self):
        return JobSerializer

    @staticmethod
    def _chosen_model(user, value, workspace_id):
        """The model picked in the chat for this request, accepted only if it is in that person's model menu."""
        if not value:
            return None
        if not isinstance(value, dict) or not isinstance(value.get('model_id'), str):
            raise ValidationError({'params': 'model must be {provider, model_id}.'})
        provider, model_id = str(value.get('provider') or ''), value['model_id'][:100]
        if provider in ('auto', 'free', '') or model_id in ('auto', 'free'):
            return None  # "Auto": RADAI picks, as before
        if provider not in ('anthropic', 'openai', 'gemini'):
            raise ValidationError({'params': 'Drawings can be read by Claude, OpenAI or Gemini models.'})
        from apps.core.ai_workspace_views import conversation_models, workspace_for
        workspace = workspace_for(user, int(workspace_id))[0] if str(workspace_id or '').isdigit() else None
        menu, _pool, _restricted = conversation_models(user, workspace)
        if not any(row['provider'] == provider and row['model_id'] == model_id for row in menu):
            raise ValidationError({'params': f'{model_id} is not one of the models you can use here.'})
        return {'provider': provider, 'model_id': model_id}

    @staticmethod
    def _deliverable_params(params):
        """The checked parts of a deliverable request (the AI model proposed them, so nothing is taken on trust)."""
        from .deliverables import MAX_COLUMNS, MAX_SOURCES
        clean = {'doc_id': str(params.get('doc_id') or '').strip().upper()[:12]}
        for name, limit, size in (('sources', MAX_SOURCES, 1000), ('legend', 3, 1000), ('columns', MAX_COLUMNS, 60)):
            value = params.get(name)
            if not value:
                continue
            if not isinstance(value, list) or len(value) > limit or not all(isinstance(v, str) and 0 < len(v.strip()) <= size for v in value):
                raise ValidationError({'params': f'{name} must be a list of up to {limit} texts.'})
            clean[name] = list(dict.fromkeys(v.strip() for v in value))
        if params.get('focus'):
            clean['focus'] = str(params['focus'])[:500]
        return clean

    @staticmethod
    def _drawing_params(params):
        """Options of every drawing action: which clouds count, and checking an existing list instead of drafting."""
        from .clouds import CHOICES
        choice = str(params.get('clouds') or 'all').lower()
        if choice not in CHOICES:
            raise ValidationError({'params': f'clouds must be one of: {", ".join(CHOICES)}.'})
        check = params.get('check') is True
        return {**({'clouds': choice} if choice != 'all' else {}), **({'check': True} if check else {}),
                **({'against': str(params['against'])[:1000]} if check and params.get('against') else {})}

    @action(detail=False, methods=['get'])
    def plan(self, request):
        """What a deliverable action would read and where it saves (shown on the card before the person runs it)."""
        from .deliverables import plan
        require_action(request.user, 'read')
        scope = get_object_or_404(visible_scopes(request.user), pk=valid_uuid(request.query_params.get('scope')))
        try:
            return Response(plan(scope, request.query_params.get('doc_id', '').upper(), request.query_params.getlist('source')[:40],
                                 request.query_params.getlist('attachment')[:20], request.query_params.get('check') == '1',
                                 request.query_params.get('against')))
        except ValueError as exc:
            raise ValidationError({'params': str(exc)})

    def create(self, request):
        from . import deliverables, list_check
        from .automation import config, kinds, pid_files, start
        kind = request.data.get('kind')
        if kind not in kinds():
            raise ValidationError({'kind': f'Choose one of: {", ".join(kinds())}.'})
        scope = get_object_or_404(visible_scopes(request.user), pk=valid_uuid(request.data.get('scope')))
        if not can_upload_scope(request.user, scope):
            raise PermissionDenied('You need upload access to this project folder to run this.')
        params = request.data.get('params') or {}
        if not isinstance(params, dict):
            raise ValidationError({'params': 'Must be an object.'})
        pids = params.get('pids')
        if pids is not None and (not isinstance(pids, list) or len(pids) > 40 or not all(isinstance(v, str) for v in pids)):
            raise ValidationError({'params': 'pids must be a list of up to 40 file names.'})
        origin = request.data.get('origin') if isinstance(request.data.get('origin'), dict) else {}
        attached = params.get('attachments')
        details, drawing = {}, self._drawing_params(params)
        if kind == 'deliverable':
            details = self._deliverable_params(params)
            if details['doc_id'] == deliverables.LINE_LIST:  # the line list has its own builder
                kind, pids, details = 'line_list', details.get('sources'), {}
        if kind == 'line_list' and drawing.get('check'):
            try:
                list_check.target(scope, config('line_list', scope)['output_folder'], drawing.get('against'))
            except ValueError as exc:
                raise ValidationError({'params': str(exc)})
        if kind == 'line_list' and attached:
            # P&IDs attached to the chat: save them into the project's P&ID folder first, then use them.
            saved = self._save_chat_attachments(request.user, scope, attached, origin.get('conversation'),
                                                f"{scope.relative_path}/{config('line_list', scope)['pid_folder']}")
            pids = list(dict.fromkeys((pids or []) + saved))
        if kind == 'line_list' and not pid_files(scope, only=pids):
            raise ValidationError({'params': 'No matching P&ID PDFs in this project\'s P&ID folder.'})
        model = self._chosen_model(request.user, params.get('model'), origin.get('ai_workspace'))
        if kind == 'deliverable':
            try:
                deliverables.plan(scope, details['doc_id'], details.get('sources'), attached, drawing.get('check'), drawing.get('against'))
                if details.get('legend'):
                    deliverables.plan(scope, details['doc_id'], details['legend'])
            except ValueError as exc:
                raise ValidationError({'params': str(exc)})
        running = scope.jobs.filter(kind=kind, status__in=['queued', 'running'],
                                    **({'params__doc_id': details['doc_id']} if details else {})).first()
        if running:
            return Response(JobSerializer(running).data, status=200)
        from apps.ai_budget.hooks import gate
        gate(request.user, scope.project)  # AI vision may be used: the project's AI budget must allow it
        if kind == 'deliverable' and attached:
            folder = deliverables.attachment_folder(scope, details['doc_id'])
            saved = self._save_chat_attachments(request.user, scope, attached, origin.get('conversation'), folder,
                                                deliverables.READABLE)
            below = folder[len(scope.relative_path) + 1:]
            details['sources'] = list(dict.fromkeys(details.get('sources', []) + [f'{below}/{name}' for name in saved]))
        job_params = {**details, **drawing, **({'pids': pids} if pids else {}), **({'model': model} if model else {})}
        job = ReplicaJob.objects.create(scope=scope, kind=kind, params=job_params,
                                        requested_by=request.user,
                                        origin={k: v for k, v in origin.items() if k in ('ai_workspace', 'conversation')})
        ReplicaChange.objects.create(scope=scope, actor=request.user, action='job', path=scope.relative_path,
                                     detail={'kind': kind, 'job': str(job.pk)})
        start(job)
        job.refresh_from_db()
        return Response(JobSerializer(job).data, status=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, ReplicaAdminPermission])
def managed_import_standard(request):
    """Administrators: load the Project Setup Standard from a zip of the Project Setup Tool, or the built-in copy."""
    upload = request.FILES.get('file')
    if upload:
        if upload.size > managed.MAX_STANDARD_ZIP_BYTES:
            raise ValidationError('The zip is larger than 50 MB.')
        files = managed.files_from_zip(upload)
        origin = f'zip {upload.name}'[:200]
    elif request.data.get('source') == 'default':
        files = managed.files_from_dir(managed.default_standard_dir())
        origin = 'built-in standard'
    else:
        raise ValidationError('Upload a zip of the Project Setup Tool, or choose the built-in standard.')
    if not files:
        raise ValidationError('No files found.')
    scope, count = managed.import_standard(files, request.user)
    folders = managed.standard_folders(scope) or []
    if not folders:
        raise ValidationError(f'{count} files imported, but "{managed.FOLDER_CSV}" is missing or has no Path rows.')
    ReplicaChange.objects.create(scope=scope, actor=request.user, action='import_standard', path=scope.relative_path,
                                 detail={'origin': origin, 'files': count, 'folders': len(folders)})
    return Response({'files': count, 'folders': len(folders), 'scope': str(scope.pk)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, ReplicaAdminPermission])
def managed_setup_all(request):
    """Administrators: build or complete the folder of every project without a finished folder (in the background)."""
    import threading
    from django.conf import settings as django_settings
    from django.db import close_old_connections
    completed = set(ReplicaScope.objects.filter(source__mode='managed', source__purpose='projects',
                                                setup_status='completed').values_list('project_id', flat=True))
    from .listing import is_listed
    pending = [project.pk for project in Project.objects.filter(is_deleted=False).exclude(pk__in=completed) if is_listed(project)]
    if not pending:
        return Response({'queued': 0})
    if not managed.ensure_standard(request.user):
        raise ValidationError('Import the Project Setup Standard first.')
    actor_id = request.user.pk

    def run(project_ids=tuple(pending)):
        from django.contrib.auth import get_user_model
        close_old_connections()
        actor = get_user_model().objects.filter(pk=actor_id).first()
        try:
            for project in Project.objects.filter(pk__in=project_ids):
                try:
                    managed.setup_project(project, actor)
                except Exception:  # noqa: BLE001 - recorded on that project's folder; continue with the rest
                    logger.exception('Bulk setup failed for project %s', project.pk)
        finally:
            close_old_connections()
    if getattr(django_settings, 'FILE_REPLICA_JOBS_INLINE', False):
        run()
    else:
        transaction.on_commit(lambda: threading.Thread(target=run, daemon=True, name='replica-setup-all').start())
    return Response({'queued': len(pending)}, status=202)
