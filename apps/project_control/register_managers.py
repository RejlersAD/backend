"""Who can be named as the engineering register's Project Manager.

Naming someone here is a label on the register. It gives no project role, membership, module or approval right:
those come only from the project team (Project Control) and Roles & Access.
"""
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from apps.core.task_assignment_policy import eligible_employees
from apps.rbac.approval_eligibility import _title, has_business_position

# Exact official positions (the employee record kept by HR), matched without regard to case or punctuation.
MANAGER_POSITIONS = ('Project Manager', 'LOB (Level of Business)')  # as listed in organization_catalog
ACCEPTED_TITLES = (*MANAGER_POSITIONS, 'LOB', 'Level of Business')    # the same position written shorter
NAME_LIMIT = 160


def _clean(value):
    return ' '.join(str(value or '').split())


def manager_options(project, actor):
    """Active RADAI users of the project's organization whose official position allows them to be chosen."""
    likely = Q()
    for title in ACCEPTED_TITLES:  # narrow in the database first; has_business_position makes the decision
        word = title.split()[0]
        likely |= (Q(designation__icontains=word) | Q(job_title_uae__icontains=word)
                   | Q(job_title_finland__icontains=word))
    titles = {_title(title) for title in ACCEPTED_TITLES}
    people = []
    for employee in eligible_employees(project, actor).filter(likely).select_related('user'):
        position = employee.designation or employee.job_title_uae or employee.job_title_finland
        if _title(position) in titles and has_business_position(employee.user, ACCEPTED_TITLES):
            people.append({
                'user_id': employee.user_id,
                'name': _clean(employee.user.get_full_name() or employee.get_full_name() or employee.user.email),
                'email': employee.user.email,
                'position': position,
                'department': employee.department or ''})
    names = [person['name'].casefold() for person in people]
    for person in people:
        # The register keeps the name as text, so two people with one name are told apart by email.
        shared = names.count(person['name'].casefold()) > 1
        person['label'] = (f"{person['name']} ({person['email']})" if shared else person['name'])[:NAME_LIMIT]
    return people


def match_manager(text, people):
    """The one eligible person this saved or imported text names (label, name or email), or None."""
    wanted = _clean(text).casefold()
    found = [person for person in people
             if wanted and wanted in (person['label'].casefold(), person['name'].casefold(), person['email'].casefold())]
    return found[0] if len(found) == 1 else None


def chosen_manager(project, actor, user_id):
    """Refuse anyone who is not an eligible person right now."""
    if isinstance(user_id, bool) or not str(user_id).isdigit():
        raise ValidationError({'project_manager_id': 'Choose a person from the list.'})
    person = next((p for p in manager_options(project, actor) if p['user_id'] == int(user_id)), None)
    if person is None:
        raise ValidationError({'project_manager_id': 'Choose an active RADAI user whose position is '
                               f'{" or ".join(MANAGER_POSITIONS)}.'})
    return person


def with_manager_match(info, project, actor):
    """Tell the page whether the saved name is still an eligible RADAI user. The name itself is never changed."""
    name = info['typed_project_manager']
    person = match_manager(name, manager_options(project, actor)) if name and not info['team_project_managers'] else None
    return {**info, 'project_manager_user': person}
