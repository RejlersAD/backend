"""Tender disciplines compared with the disciplines recorded in HR (Opportunity Analysis).

Read-only. The vocabulary is HR's own discipline list, never a list in the code. A matching
discipline only indicates that Rejlers employs people in it; it does not show that they are
available for this project. Availability stays unknown until Planning provides reliable workload
data. Exact headcounts are returned only to users of the HR Management service.
"""
import re

from django.db.models import Count

REQUIREMENT_LIMIT = 15
TEXT_LIMIT = 300
EMPLOYED = ('active', 'probation')
HR_MODULE = 'hr_management'
# Words that name no particular discipline.
GENERIC = {'engineering', 'engineer', 'engineers', 'general', 'other', 'others', 'services', 'service',
           'support', 'technical', 'staff', 'team', 'department'}
NOTE = ('A matching discipline shows that Rejlers employs people in it; it does not establish their '
        'availability for this project. Exact headcounts are shown only to authorized HR users.')


def _tokens(text):
    return set(re.findall(r'[a-z0-9]+(?:&[a-z0-9]+)*', str(text or '').casefold()))


def hr_disciplines():
    """{discipline name: employees} for employed staff, from HR's own discipline field."""
    from apps.hr_core.models import EmployeeMaster

    merged = {}
    rows = (EmployeeMaster.objects.filter(employment_status__in=EMPLOYED).exclude(payroll_discipline='')
            .values('payroll_discipline').annotate(employees=Count('pk')))
    for row in rows:
        name = ' '.join(row['payroll_discipline'].split())
        key = name.casefold()
        if key in merged:
            merged[key]['employees'] += row['employees']
        else:
            merged[key] = {'name': name, 'employees': row['employees']}
    return list(merged.values())


def match_disciplines(requirements, disciplines):
    """Each tender discipline row, with the HR disciplines whose every word it contains.

    An HR discipline named only with generic words ("Engineering") would match almost any line,
    so it never counts as a reliable match on its own.
    """
    vocabulary = [(row, _tokens(row['name'])) for row in disciplines if not _tokens(row['name']) <= GENERIC]
    result = []
    for row in requirements:
        words = _tokens(row['requirement'])
        matched = [discipline for discipline, tokens in vocabulary if tokens and tokens <= words]
        result.append({**row, 'status': 'represented' if matched else 'unknown', 'disciplines': matched})
    return result


def requirement_rows(evaluation):
    facts = ((evaluation or {}).get('opportunity_summary') or {}).get('project_facts') or {}
    rows, seen = [], set()
    for fact in facts.get('disciplines') or []:
        text = ' '.join(str(fact.get('value') or fact.get('finding') or '').split())
        if len(text) < 4 or text.casefold() in seen:
            continue
        seen.add(text.casefold())
        rows.append({'requirement': text[:TEXT_LIMIT] + ('…' if len(text) > TEXT_LIMIT else ''),
                     'source_file': fact.get('source_file', ''), 'source_page': fact.get('source_page', '')})
        if len(rows) >= REQUIREMENT_LIMIT:
            break
    return rows


def availability():
    """Always unknown for now, with the reason Planning cannot answer it."""
    from apps.planning_intelligence.schedule_models import ScheduleResource

    linked = ScheduleResource.objects.filter(employee__isnull=False).exists()
    reason = ('Planning workload cannot be verified: Planning resources are not linked to employees.' if not linked else
              'Planning workload for this project period is not yet calculated.')
    return {'status': 'unknown', 'reason': reason}


def resource_evidence(evaluation, actor):
    from apps.rbac.action_policy import module_action_allowed

    can_view_headcount = module_action_allowed(actor, HR_MODULE, 'read')
    disciplines = hr_disciplines()
    rows = match_disciplines(requirement_rows(evaluation), disciplines)
    for row in rows:
        row['disciplines'] = [{'name': item['name'], **({'employees': item['employees']} if can_view_headcount else {})}
                              for item in row['disciplines']]
    represented = sum(row['status'] == 'represented' for row in rows)
    return {'requirements': rows, 'availability': availability(), 'hr_disciplines_recorded': bool(disciplines),
            'can_view_headcount': can_view_headcount, 'note': NOTE,
            'counts': {'requirements': len(rows), 'represented': represented, 'unknown': len(rows) - represented}}
