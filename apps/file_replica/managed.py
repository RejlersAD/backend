"""RADAI-managed project files: S3 is the master copy, RADAI is the file manager.

Two managed sources exist:
- purpose 'standard': the Project Setup Standard (a copy of R:\\Projects\\RADAI\\Project Setup Tool),
  which administrators edit like any other folder;
- purpose 'projects': one top-level folder (scope) per enterprise project, built from that standard.

Bytes live in the private replica storage (the rejlers-radai-projects bucket); the folder tree,
versions, trash, grants and audit trail live in the database. Nothing is ever hard-deleted here:
a deleted file or folder goes to the trash with all its versions and can be restored.
"""
import csv
import hashlib
import io
import logging
import mimetypes
import re
import uuid

from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Max, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import ReplicaChange, ReplicaEntry, ReplicaScope, ReplicaSource, ReplicaVersion
from .paths import normalize_path, path_key

logger = logging.getLogger(__name__)

PROJECTS_NAME = 'RADAI projects (S3)'
STANDARD_NAME = 'Project Setup Standard'
STANDARD_ROOT = 'Project Setup Tool'

# Paths inside the standard, exactly as in R:\Projects\RADAI\Project Setup Tool (New-Project.ps1).
FOLDER_CSV = '_Setup/Folder Structure.csv'
REGISTER_TEMPLATE = '_Setup/Deliverables Register Template.xlsx'
LOG_TEMPLATES = '_Setup/Templates'
STANDARD_TEMPLATES = 'Standard Templates'
FILING_MATRIX = 'Documentation/Filing Matrix.xlsx'
# The parts of the setup tool that drive project setup; everything else stays on R:.
STANDARD_IMPORT_PATHS = (FOLDER_CSV, REGISTER_TEMPLATE, LOG_TEMPLATES, STANDARD_TEMPLATES, FILING_MATRIX)

PM_FOLDER = '2. Project Management'
ENGINEERING_FOLDER = '5. Engineering'
BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|]')
MAX_UPLOAD_BYTES = 1024 * 1024 * 1024


class ManagedError(ValidationError):
    pass


# --------------------------------------------------------------------------- sources and scopes

def _source(purpose, name):
    source = ReplicaSource.objects.filter(mode='managed', purpose=purpose).order_by('created_at').first()
    if source:
        return source
    return ReplicaSource.objects.create(name=name, root_path=f'radai://{purpose}', mode='managed',
                                        purpose=purpose, enabled=True, max_file_size_mb=1024)


def projects_source():
    return _source('projects', PROJECTS_NAME)


def standard_source():
    return _source('standard', STANDARD_NAME)


def standard_scope(create=False):
    source = standard_source() if create else ReplicaSource.objects.filter(mode='managed', purpose='standard').first()
    if not source:
        return None
    scope = source.scopes.filter(path_key=path_key(STANDARD_ROOT)).first()
    if scope or not create:
        return scope
    scope = ReplicaScope.objects.create(source=source, relative_path=STANDARD_ROOT, path_key=path_key(STANDARD_ROOT),
                                        access_enabled=False)
    _ensure_root(scope)
    return scope


def is_managed(scope):
    return scope.source.mode == 'managed'


def project_folder_name(project):
    """'<code> <name>', with characters Windows forbids replaced by '-' (as New-Project.ps1)."""
    code = BAD_NAME_CHARS.sub('-', (project.code or '').strip())
    name = BAD_NAME_CHARS.sub('-', (project.name or '').strip())
    folder = re.sub(r'\s+', ' ', f'{code} {name}').strip().rstrip('. ')
    return folder[:200] or f'Project {project.pk}'


def project_scope(project):
    return ReplicaScope.objects.filter(source__mode='managed', source__purpose='projects', project=project).first()


# --------------------------------------------------------------------------- entries

def _join(parent, name):
    return f'{parent}/{name}' if parent else name


def _clean_name(name):
    if not isinstance(name, str) or not name.strip():
        raise ManagedError('Enter a name.')
    name = name.strip()
    normalize_path(name)  # rejects separators, traversal and Windows-reserved characters
    if '/' in name or len(name) > 255:
        raise ManagedError('A name cannot contain "/" and must be at most 255 characters.')
    return name


def _live(scope):
    return ReplicaEntry.objects.filter(scope=scope, deleted_at__isnull=True)


def get_entry(scope, path):
    return _live(scope).filter(path_key=path_key(path)).first()


def _audit(scope, actor, action, path, entry=None, **detail):
    ReplicaChange.objects.create(scope=scope, entry=entry, actor=actor if getattr(actor, 'pk', None) else None,
                                 action=action, path=path, detail=detail)


def _ensure_root(scope):
    root = get_entry(scope, scope.relative_path)
    if root:
        return root
    return ReplicaEntry.objects.create(
        source=scope.source, scope=scope, relative_path=scope.relative_path,
        normalized_path=scope.relative_path.casefold(), path_key=path_key(scope.relative_path),
        parent_path='', name=scope.relative_path, is_directory=True, status='available',
        modified_at=timezone.now(), last_seen_at=timezone.now(),
    )


def _require_inside(scope, path):
    path = normalize_path(path)
    if path != scope.relative_path and not path.casefold().startswith(scope.relative_path.casefold() + '/'):
        raise ManagedError('That path is outside this project folder.')
    return path


def ensure_folder(scope, path, actor=None, audit=True):
    """Create a folder and any missing parents. Returns (entry, created)."""
    path = _require_inside(scope, path)
    existing = get_entry(scope, path)
    if existing:
        if not existing.is_directory:
            raise ManagedError(f'A file named "{existing.name}" already exists there.')
        return existing, False
    parent = path.rpartition('/')[0]
    if parent:
        ensure_folder(scope, parent, actor, audit=False)
    now = timezone.now()
    try:
        with transaction.atomic():
            entry = ReplicaEntry.objects.create(
                source=scope.source, scope=scope, relative_path=path, normalized_path=path.casefold(),
                path_key=path_key(path), parent_path=parent, name=path.rpartition('/')[2],
                is_directory=True, status='available', modified_at=now, last_seen_at=now,
            )
    except IntegrityError:
        return get_entry(scope, path), False
    if audit:
        _audit(scope, actor, 'create_folder', path, entry)
    return entry, True


def put_file(scope, path, content, actor=None, modified_at=None, audit=True):
    """Store bytes at path: a new file, or a new version of an existing one. Returns (entry, created)."""
    path = _require_inside(scope, path)
    if path == scope.relative_path:
        raise ManagedError('Choose a folder inside the project for the file.')
    data = content if isinstance(content, (bytes, bytearray)) else content.read()
    if len(data) > MAX_UPLOAD_BYTES:
        raise ManagedError('Files larger than 1 GB cannot be uploaded.')
    parent, _, name = path.rpartition('/')
    ensure_folder(scope, parent, actor, audit=False)
    checksum = hashlib.sha256(data).hexdigest()
    now = timezone.now()
    with transaction.atomic():
        entry = _live(scope).select_for_update().filter(path_key=path_key(path)).first()
        created = entry is None
        if entry and entry.is_directory:
            raise ManagedError(f'A folder named "{entry.name}" already exists there.')
        if entry and entry.checksum == checksum and entry.current_version_id:
            return entry, False  # same bytes: no new version
        if created:
            entry = ReplicaEntry.objects.create(
                source=scope.source, scope=scope, relative_path=path, normalized_path=path.casefold(),
                path_key=path_key(path), parent_path=parent, name=name, is_directory=False, status='available',
                content_type=mimetypes.guess_type(name)[0] or 'application/octet-stream', last_seen_at=now,
            )
        number = (entry.versions.aggregate(n=Max('number'))['n'] or 0) + 1
        version = ReplicaVersion(id=uuid.uuid4(), entry=entry, number=number, checksum=checksum,
                                 size_bytes=len(data), modified_at=modified_at or now)
        version.file.save('content', ContentFile(bytes(data)), save=False)
        version.save()
        entry.current_version = version
        entry.checksum, entry.size_bytes, entry.modified_at = checksum, len(data), modified_at or now
        entry.status, entry.error, entry.last_seen_at = 'available', '', now
        entry.save(update_fields=['current_version', 'checksum', 'size_bytes', 'modified_at', 'status',
                                  'error', 'last_seen_at'])
    if audit:
        _audit(scope, actor, 'upload' if created else 'new_version', path, entry, version=number, size_bytes=len(data))
    from .content import schedule_index
    schedule_index(entry)  # passages for chat retrieval (RAG), built after the upload commits
    return entry, created


def read_bytes(entry):
    if not entry or entry.is_directory or not entry.current_version_id:
        return None
    with entry.current_version.file.open('rb') as handle:
        return handle.read()


def _descendants(entry):
    prefix = entry.normalized_path + '/'
    return _live(entry.scope).filter(normalized_path__startswith=prefix)


def _relocate(entry, new_path, actor, action):
    """Rename or move an entry (and, for a folder, everything inside it)."""
    scope = entry.scope
    new_path = _require_inside(scope, new_path)
    if entry.relative_path == scope.relative_path:
        raise ManagedError('Rename the project folder by renaming the project.')
    if new_path.casefold() == entry.normalized_path:
        if new_path == entry.relative_path:
            return entry
    elif get_entry(scope, new_path):
        raise ManagedError('Something with that name already exists there.')
    if entry.is_directory and new_path.casefold().startswith(entry.normalized_path + '/'):
        raise ManagedError('A folder cannot be moved into itself.')
    new_parent = new_path.rpartition('/')[0]
    parent_entry = get_entry(scope, new_parent)
    if not parent_entry or not parent_entry.is_directory:
        raise ManagedError('The destination folder does not exist.')
    old_path = entry.relative_path
    with transaction.atomic():
        children = list(_descendants(entry).select_for_update()) if entry.is_directory else []
        for item in [entry, *children]:
            path = new_path + item.relative_path[len(old_path):]
            item.relative_path, item.normalized_path, item.path_key = path, path.casefold(), path_key(path)
            item.parent_path = path.rpartition('/')[0]
            item.name = path.rpartition('/')[2]
            item.modified_at = timezone.now() if item.pk == entry.pk else item.modified_at
        # Two passes avoid transient unique-key clashes when names only change case.
        for item in [entry, *children]:
            ReplicaEntry.objects.filter(pk=item.pk).update(path_key=hashlib.sha256(f'moving:{item.pk}'.encode()).hexdigest())
        for item in [entry, *children]:
            item.save(update_fields=['relative_path', 'normalized_path', 'path_key', 'parent_path', 'name', 'modified_at'])
    _audit(scope, actor, action, new_path, entry, previous_path=old_path, items=1 + len(children))
    return entry


def rename(entry, name, actor=None):
    return _relocate(entry, _join(entry.parent_path, _clean_name(name)), actor, 'rename')


def move(entry, parent_path, actor=None):
    return _relocate(entry, _join(normalize_path(parent_path), entry.name), actor, 'move')


def trash(entry, actor=None):
    """Move an entry (and a folder's contents) to the trash; bytes and versions are kept."""
    scope = entry.scope
    if entry.relative_path == scope.relative_path:
        raise ManagedError('The project folder itself cannot be deleted.')
    now = timezone.now()
    with transaction.atomic():
        items = [entry, *(_descendants(entry).select_for_update() if entry.is_directory else [])]
        batch = uuid.uuid4().hex
        for item in items:
            ReplicaEntry.objects.filter(pk=item.pk).update(
                deleted_at=now, deleted_by=actor if getattr(actor, 'pk', None) else None, status='deleted',
                trashed_path=item.relative_path,
                # Frees the path so a new file or folder can take the same name.
                path_key=hashlib.sha256(f'trash:{batch}:{item.pk}'.encode()).hexdigest(),
            )
    _audit(scope, actor, 'delete', entry.relative_path, entry, items=len(items))
    return len(items)


def restore(entry, actor=None):
    """Bring a trashed entry (and the items deleted with it) back to its original path."""
    if not entry.deleted_at:
        raise ManagedError('That item is not in the trash.')
    scope = entry.scope
    original = entry.trashed_path
    parent = original.rpartition('/')[0]
    if get_entry(scope, original):
        raise ManagedError(f'"{original.rpartition("/")[2]}" already exists again; rename it first, then restore.')
    with transaction.atomic():
        if parent:
            ensure_folder(scope, parent, actor, audit=False)
        batch = ReplicaEntry.objects.filter(scope=scope, deleted_at=entry.deleted_at).filter(
            Q(pk=entry.pk) | Q(trashed_path__istartswith=original + '/'))
        restored = 0
        for item in batch.select_for_update():
            if get_entry(scope, item.trashed_path):
                continue
            ReplicaEntry.objects.filter(pk=item.pk).update(
                deleted_at=None, deleted_by=None, status='available', path_key=path_key(item.trashed_path),
                relative_path=item.trashed_path, normalized_path=item.trashed_path.casefold(),
                parent_path=item.trashed_path.rpartition('/')[0], trashed_path='',
            )
            restored += 1
    _audit(scope, actor, 'restore', original, entry, items=restored)
    return restored


def restore_version(entry, version, actor=None):
    """Make an older version current again, as a new version (history is never rewritten)."""
    if entry.is_directory or version.entry_id != entry.pk:
        raise ManagedError('Choose a version of this file.')
    with version.file.open('rb') as handle:
        data = handle.read()
    entry, _ = put_file(entry.scope, entry.relative_path, data, actor, audit=False)
    entry.refresh_from_db()
    _audit(entry.scope, actor, 'restore_version', entry.relative_path, entry,
           restored_from=version.number, version=entry.current_version.number if entry.current_version else None)
    return entry


# --------------------------------------------------------------------------- the standard

def standard_folders(scope=None):
    """Folder paths from '_Setup/Folder Structure.csv' in the standard (column 'Path')."""
    scope = scope or standard_scope()
    if not scope:
        return None
    raw = read_bytes(get_entry(scope, _join(scope.relative_path, FOLDER_CSV)))
    return None if raw is None else parse_folders(raw)


def parse_folders(raw):
    text = raw.decode('utf-8-sig', errors='replace')
    paths = []
    for row in csv.DictReader(io.StringIO(text)):
        value = (row.get('Path') or '').strip().replace('\\', '/').strip('/')
        if value:
            paths.append(normalize_path(value))
    return list(dict.fromkeys(paths))


def _standard_files(scope, folder):
    root = _join(scope.relative_path, folder)
    return _live(scope).filter(is_directory=False, normalized_path__startswith=root.casefold() + '/').order_by('relative_path')


def import_standard(files, actor=None):
    """Load the standard from {relative path: bytes}; paths as inside 'Project Setup Tool'."""
    scope = standard_scope(create=True)
    count = 0
    for rel, data in sorted(files.items()):
        rel = normalize_path(rel)
        if not any(rel == p or rel.startswith(p + '/') for p in STANDARD_IMPORT_PATHS):
            continue
        _, created = put_file(scope, _join(scope.relative_path, rel), data, actor)
        count += 1
    for folder in (LOG_TEMPLATES, STANDARD_TEMPLATES):
        ensure_folder(scope, _join(scope.relative_path, folder), actor, audit=False)
    return scope, count


def _stamp_register(data, project):
    """Fill the 'Project Info' sheet (B3 number, B4 name, B5 client, B8 date) as New-Project.ps1 does."""
    try:
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(data))
        if 'Project Info' not in book.sheetnames:
            return data, 'no Project Info sheet'
        sheet = book['Project Info']
        sheet['B3'] = project.code or ''
        sheet['B4'] = project.name or ''
        sheet['B5'] = project.client_name or (str(project.client) if getattr(project, 'client_id', None) else '')
        sheet['B8'] = timezone.localdate().strftime('%d-%b-%Y')
        out = io.BytesIO()
        book.save(out)
        return out.getvalue(), ''
    except Exception as exc:  # noqa: BLE001 - an unstampable register is still copied
        logger.warning('Register stamping failed for project %s: %s', project.pk, exc)
        return data, f'project details not filled in ({type(exc).__name__})'


# --------------------------------------------------------------------------- project setup

def _use_default_standard():
    """Soft-coded (FILE_REPLICA_USE_DEFAULT_STANDARD, default on): import the bundled standard when none exists."""
    from django.conf import settings
    return getattr(settings, 'FILE_REPLICA_USE_DEFAULT_STANDARD', True)


def setup_project(project, actor=None):
    """Create or complete a project's folder from the standard. Safe to run again: adds only what is missing.
    Only the departments chosen for the project are built (all of them when none were chosen; see departments.py).

    Returns a summary dict; raises nothing for a missing standard (status 'no_standard').
    """
    std = standard_scope()
    folders = standard_folders(std) if std else None
    if not folders and _use_default_standard():
        std = ensure_standard(actor)  # first use on a new installation: the bundled standard
        folders = standard_folders(std) if std else None
    if not folders:
        return {'status': 'no_standard', 'detail': 'Import the Project Setup Standard first.'}
    from .departments import project_folders
    folders = project_folders(project, folders)
    source = projects_source()
    with transaction.atomic():
        scope = project_scope(project)
        if not scope:
            folder = project_folder_name(project)
            key = path_key(folder)
            if source.scopes.filter(path_key=key).exists():
                folder = f'{folder} ({project.pk})'
                key = path_key(folder)
            scope = ReplicaScope.objects.create(source=source, relative_path=folder, path_key=key,
                                                project=project, access_enabled=True)
        scope.setup_status = 'running'
        scope.save(update_fields=['setup_status'])
    root = scope.relative_path
    summary = {'folders': 0, 'files': 0, 'warnings': []}
    try:
        _ensure_root(scope)
        # 1. Folders
        for path in folders:
            _, created = ensure_folder(scope, _join(root, path), actor, audit=False)
            summary['folders'] += int(created)
        # 1b. Standard templates: 'Standard Templates/<discipline>' -> '5. Engineering/<discipline>/00 Templates',
        #     'Standard Templates/Common' -> '2. Project Management/Templates'. README.md files are skipped.
        summary['files'] += copy_templates(scope, std, actor)
        # 2. Deliverables register (stamped with the project's details)
        number = BAD_NAME_CHARS.sub('-', project.code or str(project.pk))
        register = get_entry(std, _join(std.relative_path, REGISTER_TEMPLATE))
        register_path = _join(root, f'{PM_FOLDER}/{number} Deliverables Register.xlsx')
        if register and not get_entry(scope, register_path):
            data, warning = _stamp_register(read_bytes(register), project)
            put_file(scope, register_path, data, actor, audit=False)
            summary['files'] += 1
            if warning:
                summary['warnings'].append(f'Deliverables Register: {warning}')
        elif not register:
            summary['warnings'].append('No Deliverables Register template in the standard.')
        # 2b. Filing Matrix
        matrix = get_entry(std, _join(std.relative_path, FILING_MATRIX))
        if matrix:
            summary['files'] += _copy_missing(scope, _join(root, f'{PM_FOLDER}/Filing Matrix.xlsx'), matrix, actor)
        # 2c. Project logs: '<number> <template name>' in '2. Project Management/Logs'
        for item in _standard_files(std, LOG_TEMPLATES):
            if item.parent_path.casefold() == _join(std.relative_path, LOG_TEMPLATES).casefold() and item.name.lower().endswith('.xlsx'):
                summary['files'] += _copy_missing(scope, _join(root, f'{PM_FOLDER}/Logs/{number} {item.name}'), item, actor)
        # 3. Project info file
        info_path = _join(root, 'Project Info.txt')
        if not get_entry(scope, info_path):
            client = project.client_name or (str(project.client) if getattr(project, 'client_id', None) else '')
            who = getattr(actor, 'email', '') or getattr(getattr(project, 'owner', None), 'email', '') or 'RADAI'
            text = '\r\n'.join([
                f'Project No   : {project.code}', f'Project Name : {project.name}', f'Client       : {client}',
                f'Created      : {timezone.localtime().strftime("%d-%b-%Y %H:%M")} by {who}', '',
            ])
            put_file(scope, info_path, text.encode('utf-8-sig'), actor, audit=False)
            summary['files'] += 1
    except Exception as exc:
        logger.exception('Project file setup failed for project %s', project.pk)
        ReplicaScope.objects.filter(pk=scope.pk).update(
            setup_status='failed', setup_detail={**summary, 'error': f'{type(exc).__name__}: {exc}'[:500]})
        _audit(scope, actor, 'setup_failed', root, error=f'{type(exc).__name__}: {exc}'[:500])
        raise
    ReplicaScope.objects.filter(pk=scope.pk).update(setup_status='completed', setup_detail=summary,
                                                    setup_completed_at=timezone.now())
    _audit(scope, actor, 'setup', root, folders_created=summary['folders'], files_created=summary['files'])
    return {'status': 'completed', 'scope': str(scope.pk), 'folder': root, **summary}


def copy_templates(scope, std, actor=None, only=None):
    """Copy missing standard templates for the disciplines the project has (or just those in `only`)."""
    root = scope.relative_path
    disciplines = _live(scope).filter(is_directory=True, parent_path__iexact=_join(root, ENGINEERING_FOLDER))
    targets = {d.name.casefold(): _join(d.relative_path, '00 Templates') for d in disciplines}
    targets['common'] = _join(root, f'{PM_FOLDER}/Templates')
    if only is not None:
        wanted = {name.casefold() for name in only}
        targets = {name: path for name, path in targets.items() if name in wanted}
    tpl_root = _join(std.relative_path, STANDARD_TEMPLATES)
    copied = 0
    for item in _standard_files(std, STANDARD_TEMPLATES):
        rel = item.relative_path[len(tpl_root) + 1:]
        group, _, inner = rel.partition('/')
        if not inner or item.name.casefold() == 'readme.md' or group.casefold() not in targets:
            continue
        copied += _copy_missing(scope, _join(targets[group.casefold()], inner), item, actor)
    return copied


def _copy_missing(scope, path, standard_entry, actor):
    if get_entry(scope, path):
        return 0
    data = read_bytes(standard_entry)
    if data is None:
        return 0
    put_file(scope, path, data, actor, audit=False)
    return 1


# --------------------------------------------------------------------------- default standard (production)

def default_standard_dir():
    """Bundled copy of the Project Setup Tool's setup files; override with FILE_REPLICA_DEFAULT_STANDARD_DIR."""
    from pathlib import Path
    from django.conf import settings
    configured = getattr(settings, 'FILE_REPLICA_DEFAULT_STANDARD_DIR', '')
    return Path(configured) if configured else Path(__file__).resolve().parent / 'standard_default' / STANDARD_ROOT


def files_from_dir(path):
    from pathlib import Path
    path = Path(path)
    return {item.relative_to(path).as_posix(): item.read_bytes() for item in path.rglob('*') if item.is_file()} if path.is_dir() else {}


MAX_STANDARD_ZIP_BYTES = 50 * 1024 * 1024
MAX_STANDARD_ZIP_FILES = 2000


def files_from_zip(fileobj):
    """{relative path: bytes} from a zip of the Project Setup Tool (with or without the top folder)."""
    import zipfile
    try:
        archive = zipfile.ZipFile(fileobj)
    except zipfile.BadZipFile:
        raise ManagedError('Upload a .zip of the Project Setup Tool folder.')
    entries = [info for info in archive.infolist() if not info.is_dir()]
    if len(entries) > MAX_STANDARD_ZIP_FILES or sum(info.file_size for info in entries) > MAX_STANDARD_ZIP_BYTES:
        raise ManagedError('The zip is too large (at most 2000 files and 50 MB unpacked).')
    prefix = STANDARD_ROOT + '/'
    files = {}
    for info in entries:
        name = info.filename.replace(chr(92), '/')  # Windows zips may use backslashes
        files[name[len(prefix):] if name.startswith(prefix) else name] = archive.read(info)
    return files


def ensure_standard(actor=None):
    """The standard's scope, importing the bundled default the first time if none was imported yet."""
    scope = standard_scope()
    if scope and standard_folders(scope):
        return scope
    files = files_from_dir(default_standard_dir())
    if not files:
        return scope
    scope, _count = import_standard(files, actor)
    logger.info('Imported the bundled Project Setup Standard (%s files).', len(files))
    return scope
