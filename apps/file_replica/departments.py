"""Which departments (engineering disciplines) a project's folder has.

A department is a folder directly under '5. Engineering' in the Project Setup Standard ('5.3 Piping'); its folders
are that one and any folder of the same name elsewhere in the standard ('8. Deliverables & Transmittals/5.3 Piping').
Everything else is common to every project.

The choice is kept on the project as custom_fields['project_files_departments'] = ['5.3 Piping', ...], so it can be
sent when the project is created. No choice means every department, including ones added to the standard later.
"""
import re

from django.db import transaction

from apps.core.project_models import Project

from . import managed

FIELD = 'project_files_departments'
TEMPLATES = '00 Templates'


def _key(name):
    """'5.3 Piping' -> '5.3', so renaming a department in the standard keeps the choice; unnumbered names match whole."""
    number = re.match(r'\s*(\d+(?:\.\d+)+)\b', name)
    return number.group(1) if number else name.strip().casefold()


def names(folders):
    prefix = managed.ENGINEERING_FOLDER.casefold() + '/'
    return list(dict.fromkeys(path.split('/')[1] for path in folders if path.casefold().startswith(prefix)))


def of_path(path, departments):
    """The department a standard folder belongs to, or None for a common folder."""
    parts = path.split('/')
    return next((d for d in departments if len(parts) > 1 and d.casefold() == parts[1].casefold()), None)


def standard():
    """The standard's folder paths (the bundled ones until a standard is imported)."""
    folders = managed.standard_folders()
    if not folders and managed._use_default_standard():
        source = managed.default_standard_dir() / managed.FOLDER_CSV
        folders = managed.parse_folders(source.read_bytes()) if source.is_file() else []
    return folders or []


def catalogue():
    folders = standard()
    departments = names(folders)
    owners = [of_path(path, departments) for path in folders]
    return {'departments': [{'name': d, 'folders': owners.count(d)} for d in departments],
            'common_folders': owners.count(None)}


def chosen(project, departments):
    """The project's departments out of those in the standard; all of them when nothing usable was chosen."""
    value = (project.custom_fields or {}).get(FIELD)
    wanted = {_key(item) for item in value if isinstance(item, str)} if isinstance(value, list) else set()
    return [d for d in departments if _key(d) in wanted] or list(departments)


def project_folders(project, folders):
    """The standard folders this project gets."""
    departments = names(folders)
    keep = set(chosen(project, departments))
    return [path for path in folders if of_path(path, departments) in keep | {None}]


def validate(value, departments):
    if not isinstance(value, list) or not value or not all(isinstance(item, str) for item in value):
        raise managed.ManagedError({'departments': 'Choose at least one department.'})
    known = {d.casefold(): d for d in departments}
    unknown = [item for item in value if item.casefold() not in known]
    if unknown:
        raise managed.ManagedError({'departments': f'Not in the Project Setup Standard: {", ".join(unknown)[:200]}.'})
    wanted = {item.casefold() for item in value}
    return [d for d in departments if d.casefold() in wanted]


def save_choice(project, selected, departments):
    """Remember the choice (only this key of custom_fields changes). Every department = no restriction."""
    with transaction.atomic():
        row = Project.objects.select_for_update().get(pk=project.pk)
        fields = dict(row.custom_fields or {})
        if len(selected) == len(departments):
            fields.pop(FIELD, None)
        else:
            fields[FIELD] = list(selected)
        if fields != (row.custom_fields or {}):
            row.custom_fields = fields
            row.save(update_fields=['custom_fields', 'updated_at'])
    project.custom_fields = fields


def can_choose(user, scope, editor=None):
    """Administrators, folder editors, the project's owner and its project managers."""
    from .permissions import can_edit_scope, reaches_as_team_member
    if scope.source.mode != 'managed' or scope.source.purpose != 'projects' or not scope.project_id:
        return False
    return (can_edit_scope(user, scope) if editor is None else editor) or reaches_as_team_member(user, scope) and (
        scope.project.owner_id == user.pk
        or scope.project.memberships.filter(user=user, is_active=True, role='project_manager').exists())


def _roots(scope, folders, department):
    """The department's top folders that exist in this project."""
    tops = dict.fromkeys('/'.join(path.split('/')[:2]) for path in folders if of_path(path, [department]))
    rows = (managed.get_entry(scope, f'{scope.relative_path}/{top}') for top in tops)
    return [row for row in rows if row and row.is_directory]


def _team_files(roots):
    """How many files people put there: everything except templates as setup copied them."""
    count = 0
    for root in roots:
        files = managed._descendants(root).filter(is_directory=False)
        copied = files.filter(normalized_path__startswith=f'{root.relative_path}/{TEMPLATES}/'.casefold(),
                              current_version__number=1, current_version__checksum__in=_template_checksums())
        count += files.count() - copied.count()
    return count


def _template_checksums():
    std = managed.standard_scope()
    return list(managed._standard_files(std, managed.STANDARD_TEMPLATES).values_list('current_version__checksum', flat=True)) if std else []


def state(scope):
    """Each department of the standard, whether this project has its folder, and how many files are in it."""
    folders = standard()
    rows = []
    for row in catalogue()['departments']:
        roots = _roots(scope, folders, row['name'])
        rows.append({**row, 'included': bool(roots), 'files': _team_files(roots)})
    return rows


def change(scope, value, actor=None):
    """Give the project exactly these departments. A new one gets its folders and templates; one no longer wanted
    goes to the trash, unless people have put files in it: then it stays, and stays chosen."""
    folders = standard()
    departments = names(folders)
    selected = validate(value, departments)
    added, removed, kept = [], [], []
    with transaction.atomic():
        for department in departments:
            roots = _roots(scope, folders, department)
            if department in selected:
                if not roots:
                    for path in folders:
                        if of_path(path, [department]):
                            managed.ensure_folder(scope, f'{scope.relative_path}/{path}', actor, audit=False)
                    added.append(department)
            elif roots:
                files = _team_files(roots)
                if files:
                    kept.append({'name': department, 'files': files})
                else:
                    for root in roots:
                        managed.trash(root, actor)
                    removed.append(department)
        if added:
            managed.copy_templates(scope, managed.ensure_standard(actor), actor, only=added)
        keep = {*selected, *(row['name'] for row in kept)}
        save_choice(scope.project, [d for d in departments if d in keep], departments)
        if added or removed:
            managed._audit(scope, actor, 'departments', scope.relative_path, added=added, removed=removed)
    return {'added': added, 'removed': removed, 'kept': kept, 'departments': state(scope)}
