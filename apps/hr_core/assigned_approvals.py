"""The signed-in person's own pending decisions in HR, payroll and timesheet workflows.

Approvers outside HR (line managers, project managers, named reviewers) decide from
this list on the Approvals page. Each row is built only after the same check the
decision itself uses, and carries only what is needed to decide, so it opens none of
the HR registers. Leave has its own queue: payroll/leave-requests/pending-for-me/.
"""
from django.db.models import F, Q
from rest_framework import viewsets
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .models import EmployeeServiceRequest, HRWorkflowTask, OvertimeRequest, PerformanceGoal, PromotionCase
from .workflows import HRWorkflowService


def _details(*pairs):
    return [{'label': label, 'value': str(value)} for label, value in pairs if value not in (None, '', [])]


def _hours(value):
    return f'{value.normalize():f} hours'


def _period(start, end):
    if not start:
        return ''
    return f'{start:%d %b %Y}' if not end or start == end else f'{start:%d %b %Y} to {end:%d %b %Y}'


def _row(kind, label, pk, *, title, requester, department, stage, submitted_at, details,
         approve, reject, reference='', priority=''):
    return {
        'id': str(pk), 'approval_queue_id': f'{kind}:{pk}', 'kind': kind, 'kind_label': label,
        'reference': reference or label, 'title': title, 'requester_name': requester,
        'department': department, 'approval_stage': stage, 'submitted_at': submitted_at,
        'priority': priority, 'details': details, 'can_decide': True,
        'decisions': {'approve': approve, 'reject': reject},
    }


def _command(url, **payload):
    return {'url': url, 'payload': payload}


def _workflow_rows(user):
    tasks = HRWorkflowTask.objects.filter(
        status='pending', instance__status='pending', stage_id=F('instance__current_stage_id'),
    ).exclude(instance__subject_type='payroll.leave_request').select_related(
        'stage', 'instance__employee__manager', 'instance__definition')
    stages = {task.instance_id: task.stage.name for task in tasks if HRWorkflowService.can_act(task, user)}
    if not stages:
        return
    pending = {'workflow_instance_id__in': stages, 'status': 'pending'}
    for item in OvertimeRequest.objects.filter(**pending).select_related('employee', 'requested_by'):
        base = f'/hr/overtime-requests/{item.pk}/'
        days = ', '.join(f"{day['work_date']} ({day['requested_hours']} h)" for day in item.day_entries or [])
        yield _row('overtime', 'Overtime', item.pk, title=item.reason,
            requester=item.employee.get_display_name(), department=item.employee.department,
            stage=stages[item.workflow_instance_id], submitted_at=item.created_at,
            details=_details(('Work date', '' if days else f'{item.work_date:%d %b %Y}'), ('Days', days),
                             ('Hours requested', _hours(item.requested_hours)),
                             ('Compensation', item.get_compensation_type_display() if item.compensation_type else ''),
                             ('Reason', item.reason),
                             ('Submitted by', item.requested_by.get_full_name() if item.requested_by else '')),
            approve=_command(f'{base}approve/'), reject=_command(f'{base}reject/'))
    for item in EmployeeServiceRequest.objects.filter(**pending).select_related('employee'):
        base = f'/hr/service-requests/{item.pk}/'
        yield _row('service', item.get_request_type_display(), item.pk, reference=item.request_number, title=item.title,
            requester=item.employee.get_display_name(), department=item.employee.department,
            stage=stages[item.workflow_instance_id], submitted_at=item.submitted_at or item.created_at,
            priority=item.priority,
            details=_details(('Amount', f'{item.currency} {item.amount:,.2f}' if item.amount is not None else ''),
                             ('Period', _period(item.start_date, item.end_date)), ('Destination', item.destination),
                             ('Category', item.category), ('Cost center', item.cost_center),
                             ('Description', item.description)),
            approve=_command(f'{base}approve/'), reject=_command(f'{base}reject/'))
    for item in PromotionCase.objects.filter(**pending).select_related('employee'):
        base = f'/hr/promotion-cases/{item.pk}/'
        yield _row('promotion', 'Promotion', item.pk, title=f'{item.current_title} to {item.proposed_title}',
            requester=item.employee.get_display_name(), department=item.employee.department,
            stage=stages[item.workflow_instance_id], submitted_at=item.created_at,
            details=_details(('Current title', item.current_title), ('Proposed title', item.proposed_title),
                             ('Proposed grade', item.proposed_grade),
                             ('Effective date', _period(item.effective_date, None)),
                             ('Justification', item.justification)),
            approve=_command(f'{base}approve/'), reject=_command(f'{base}reject/'))


def _goal_rows(user):
    from apps.rbac.approval_eligibility import assigned_approval_access
    goals = PerformanceGoal.objects.filter(status='pending', employee__manager__user=user).select_related('employee', 'cycle')
    if not goals or not assigned_approval_access(user, 'hr_management'):
        return
    for item in goals:
        yield _row('goal', 'Performance goal', item.pk, title=item.title,
            requester=item.employee.get_display_name(), department=item.employee.department,
            stage='Manager review', submitted_at=item.created_at,
            details=_details(('Cycle', item.cycle.name), ('Weight', f'{item.weight}%'),
                             ('Due date', _period(item.due_date, None)), ('Description', item.description),
                             ('Success criteria', item.success_criteria)),
            approve=_command(f'/hr/goals/{item.pk}/approve/'), reject=None)


def _reports(user, prefix):
    """Cheap pre-filter; the exact current manager is checked on every row."""
    return Q(**{f'{prefix}__rbac_profile__manager__user': user}) | Q(**{f'{prefix}__employee_master__manager__user': user})


def _work_log_rows(user):
    from apps.payroll.models import DailyWorkLog
    from apps.payroll.views import DailyWorkLogViewSet
    logs = DailyWorkLog.objects.filter(_reports(user, 'user'), approval_status='pending').select_related('user').distinct()
    for item in logs:
        if not DailyWorkLogViewSet._can_approve(user, item):
            continue
        base = f'/payroll/daily-logs/{item.pk}/'
        yield _row('worklog', 'Work log', item.pk, title=item.task_title,
            requester=item.user.get_full_name() or item.user.username,
            department=getattr(getattr(item.user, 'employee_master', None), 'department', ''),
            stage='Manager review', submitted_at=item.created_at,
            details=_details(('Date', _period(item.log_date, None)), ('Hours', _hours(item.hours_spent)),
                             ('Project', item.project_category), ('Notes', item.notes)),
            approve=_command(f'{base}approve/'), reject=_command(f'{base}reject/'))


def _site_visit_rows(user):
    from apps.site_visits.models import SiteVisitRequest
    from apps.site_visits.views import pending_for_manager
    visits = SiteVisitRequest.objects.filter(_reports(user, 'employee'), status='PENDING').select_related('site').distinct()
    for item in visits:
        if not pending_for_manager(item, user):
            continue
        base = f'/site-visits/requests/{item.pk}/'
        yield _row('sitevisit', 'Site visit', item.pk, title=item.purpose, requester=item.employee_name,
            department=item.department, stage='Manager review', submitted_at=item.created_at,
            details=_details(('Site', item.site.name), ('Period', _period(item.start_date, item.end_date)),
                             ('Purpose', item.purpose)),
            approve=_command(f'{base}approve/'), reject=_command(f'{base}reject/'))


def _exit_rows(user):
    from apps.onboarding.models import OffboardingRecord
    from apps.onboarding.rbac import can_decide_exit_project
    from apps.onboarding.views import exit_review_summary
    records = OffboardingRecord.objects.filter(project_manager_approval_status='pending').select_related('user')
    for item in records:
        if not can_decide_exit_project(item, user):
            continue
        summary = exit_review_summary(item, user)
        url = f'/onboarding/offboarding/{item.pk}/project-manager-decision/'
        yield _row('exit', 'Staff exit', item.pk, title=f'Project release for {item.employee_name}',
            requester=item.employee_name, department=item.department, stage='Project manager review',
            submitted_at=item.created_at,
            details=_details(('Position', item.position), ('Last working day', _period(item.last_working_day, None)),
                             ('Your projects', ', '.join(summary['projects']))),
            approve=_command(url, decision='approved'), reject=_command(url, decision='rejected'))


def _exit_hr_rows(user):
    from apps.onboarding.models import OffboardingRecord
    from apps.onboarding.rbac import pending_exit_hr_approval
    records = OffboardingRecord.objects.filter(
        exit_approvals__approver=user, exit_approvals__status='pending',
        exit_approvals__approval_step__in=('hr_coordinator', 'hr_approver')).distinct()
    for item in records:
        approval = pending_exit_hr_approval(item, user)
        if approval is None:
            continue
        url = f'/onboarding/offboarding/{item.pk}/hr-approval-decision/'
        yield _row('exit', 'Staff exit', item.pk, title=f'Exit approval for {item.employee_name}',
            requester=item.employee_name, department=item.department, stage=approval.get_approval_step_display(),
            submitted_at=item.created_at,
            details=_details(('Position', item.position), ('Last working day', _period(item.last_working_day, None))),
            approve=_command(url, decision='approved'), reject=_command(url, decision='rejected'))


def _manpower_rows(user):
    from apps.core.enquiry_workflow import (
        can_approve_enquiry, requisition_current_approver_id, requisition_stage_state,
    )
    from apps.core.models import Enquiry
    # Any HR Help Desk member may also decide the HR step there; this list holds only what waits for
    # this person. The help desk can hand the enquiry to a colleague while the step stays with its approver.
    for item in Enquiry.objects.filter(inquiry_type='talent_requisition', approval_status='pending'):
        if user.pk not in (item.assigned_to_id, requisition_current_approver_id(item)) or not can_approve_enquiry(user, item):
            continue
        stages, index = requisition_stage_state(item)
        facts = item.requisition_details or {}
        url = f'/enquiry/{item.pk}/requisition/'
        yield _row('manpower', 'Man power request', item.pk, reference=item.reference, title=item.subject,
            requester=item.name, department=item.department,
            stage=stages[index].get('label', '') if 0 <= index < len(stages) else '',
            submitted_at=item.created_at, priority=item.urgency,
            details=_details(('Position', facts.get('job_title')), ('Number of positions', facts.get('num_positions')),
                             ('Department', facts.get('req_department')), ('Hiring manager', facts.get('hiring_manager')),
                             ('Reason', ' - '.join(filter(None, [str(facts.get('reason') or '').replace('_', ' ').capitalize(),
                                                                 facts.get('reason_detail')]))),
                             ('Target joining', facts.get('target_join_date')),
                             ('Proposed package', facts.get('proposed_salary')), ('Selected candidate', facts.get('candidate')),
                             ('Justification', facts.get('justification') or item.message)),
            approve=_command(url, decision='approved'), reject=_command(url, decision='rejected'))


SOURCES = (_workflow_rows, _goal_rows, _work_log_rows, _site_visit_rows, _exit_rows, _exit_hr_rows, _manpower_rows)


class AssignedApprovalsView(viewsets.ViewSet):
    """GET hr/assigned-approvals/ : always the caller's own list; there is no way to ask for someone else's."""
    permission_classes = [IsAuthenticated]

    def list(self, request):
        rows = [row for source in SOURCES for row in source(request.user)]
        return Response({'count': len(rows), 'results': rows})
