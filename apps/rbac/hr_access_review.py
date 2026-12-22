"""Who holds an HR role, who should not, and what happens to their approvals without it.

HR access is for HR staff. People who only approve (line managers, project managers,
named reviewers) decide the items assigned to them from the Approvals page and need no
HR role, see approval_eligibility.assigned_approval_access.
"""
import re

from .rbac_config import ADMIN_ROLE_CODES, SENSITIVE_ROLE_CODES

HR, SUPER_ADMIN, CHECK, NOT_HR = 'hr', 'super_admin', 'check', 'not_hr'
CATEGORY_LABELS = {
    HR: 'HR staff', SUPER_ADMIN: 'Super Administrator', CHECK: 'Please check', NOT_HR: 'Not HR staff',
}
_ADMINISTRATION = re.compile(r'\badministration\b', re.IGNORECASE)


def is_super_admin(user):
    if user.is_superuser:
        return True
    profile = getattr(user, 'rbac_profile', None)
    return bool(profile and profile.is_super_admin())


def can_assign_roles(user):
    """The same people the assign_role and revoke_role commands accept."""
    profile = getattr(user, 'rbac_profile', None)
    return is_super_admin(user) or bool(
        profile and profile.roles.filter(code__in=ADMIN_ROLE_CODES, is_active=True).exists())


def classify(user):
    """(category, reason) from the employee record HR maintains, not from the role."""
    from apps.core.hr_help_desk import is_hr_staff
    from .approval_eligibility import canonical_employee
    if is_hr_staff(user):
        return HR, 'The employee record names an HR position or the HR department.'
    if is_super_admin(user):
        return SUPER_ADMIN, 'Has full access as Super Administrator, with or without this role.'
    employee = canonical_employee(user)
    if employee is None:
        return CHECK, 'There is no active employee record to check.'
    if _ADMINISTRATION.search(employee.department or ''):
        return CHECK, 'Works in Administration. HR should say whether this person does HR work.'
    return NOT_HR, 'The employee record does not name HR.'


def sensitive_role_problem(actor, profile, role, *, confirmed=False):
    """Why this grant may not go ahead: (code, message), or None when it may."""
    if role.code not in SENSITIVE_ROLE_CODES:
        return None
    if not is_super_admin(actor):
        return 'super_admin_required', f'Only a Super Administrator can give someone the {role.name} role.'
    category, reason = classify(profile.user)
    if category in (HR, SUPER_ADMIN) or confirmed:
        return None
    name = profile.user.get_full_name() or profile.user.username
    return 'confirm_sensitive_role', (
        f'{name} is not recorded as HR staff. {reason} This role opens all employee records, salaries, '
        'payslips, leave, attendance and onboarding. It is not needed to approve requests: assigned '
        'approvals appear on the Approvals page without it.')


def waiting_decisions(user):
    """Keys of everything this person could decide right now in HR workflows."""
    from apps.hr_core.assigned_approvals import SOURCES
    from apps.payroll.models import LeaveRequest
    from apps.payroll.services.leave_approval import can_review
    waiting = {row['approval_queue_id'] for source in SOURCES for row in source(user)}
    leave = LeaveRequest.objects.filter(status__in=['PENDING', 'RM_APPROVED']).select_related('leave_type', 'workflow_instance')
    waiting.update(f'leave:{item.pk}' for item in leave if can_review(item, user))
    return waiting


def probation_drafts(user):
    """Line-manager probation reviews still open. They are written on the HR Employees page."""
    from apps.onboarding.models import ProbationPerformanceReport
    return ProbationPerformanceReport.objects.filter(
        status='draft', employee__employee_master__manager__user=user).count()


def review_holders(role):
    """One plain row per active holder of the role, people to act on first."""
    from apps.hr_core.models import EmployeeMaster
    from .models import UserRole
    rows = []
    links = UserRole.objects.filter(role=role, user_profile__is_deleted=False, user_profile__user__is_active=True)
    for link in links.select_related('user_profile__user'):
        profile, user = link.user_profile, link.user_profile.user
        category, reason = classify(user)
        employee = EmployeeMaster.objects.filter(user=user).first()
        rows.append({
            'profile_id': str(profile.pk), 'user_id': user.pk,
            'name': user.get_full_name() or user.username,
            'title': (employee.designation if employee else '') or profile.job_title or '',
            'department': (employee.department if employee else '') or profile.department or '',
            'category': category, 'category_label': CATEGORY_LABELS[category], 'reason': reason,
            'other_roles': sorted(profile.roles.filter(is_active=True).exclude(pk=role.pk).values_list('name', flat=True)),
            'team_size': EmployeeMaster.objects.filter(
                manager__user=user, employment_status__in=('active', 'probation', 'notice_period')).count(),
            'waiting_decisions': len(waiting_decisions(user)),
            'probation_drafts': probation_drafts(user),
        })
    order = [NOT_HR, CHECK, SUPER_ADMIN, HR]
    return sorted(rows, key=lambda row: (order.index(row['category']), row['name'].lower()))
