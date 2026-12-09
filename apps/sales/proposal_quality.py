"""Proposal quality blockers (DEC-TP-002).

From the defects of submitted bids Q-101505 and Q-101699. They are ERROR build findings, so the
publication validator blocks sending; the Planning checks are repeated live at send time because
Planning can change after a build.
"""
from __future__ import annotations

from proposal_engine.quality import blank_numbered_rows, duration_conflict, duration_days, stated_durations
from proposal_engine.registers import deliverable_packages

# Recomputed by every build; never carried over from a kept section's previous findings.
QUALITY_CODES = {'DURATION_MISMATCH', 'EFFECTIVE_DATE_BEFORE_SUBMISSION', 'DELIVERABLES_EMPTY',
                 'QUALIFICATION_BLANK_ROW'}
PLANNING_CODES = ('DURATION_MISMATCH', 'EFFECTIVE_DATE_BEFORE_SUBMISSION')
DAYS_PER_MONTH = 30.4375


def connected_planning(quote, actor):
    """(project, issue) for the opportunity's connected Planning project, read with the actor's access.

    issue is None, 'not_connected' or 'not_verified' (connected but unreadable for this actor).
    """
    from .bid_preparation import _connection

    try:
        row, project = _connection(quote.deal, actor)
    except Exception:   # access, lineage conflict or a removed workspace: it cannot be checked
        return None, 'not_verified'
    if not row:
        return None, 'not_connected'
    return (project, None) if project is not None else (None, 'not_verified')


def _finding(severity, code, message, section=None):
    item = {'severity': severity, 'code': code, 'message': message}
    return item | ({'section': section} if section else {})


def duration_entries(provenance, sections, project):
    """[(days, label)] for the tender completion period, Planning and each overall duration drafted."""
    entries = []
    period = (provenance or {}).get('completion_period') or {}
    days = duration_days(period.get('value'))
    if days:
        entries.append((days, f"tender: {period['value']} ({period.get('source') or 'tender'})"))
    if project is not None and project.duration_months:
        months = project.duration_months
        entries.append((round(float(months) * DAYS_PER_MONTH),
                        f'Planning project {project.name}: {months.normalize():f} months'))
    for section in sections or []:
        for days, statement in stated_durations(section.get('blocks')):
            if days:
                entries.append((days, f"{section.get('title') or section.get('key')}: {statement}"))
    return entries


def quality_findings(*, provenance, sections, project, deal):
    """ERROR findings for one proposal state (drafted sections, facts and the Planning project)."""
    found = []
    entries = duration_entries(provenance, sections, project)
    if duration_conflict(entries):
        listed = '; '.join(label for _, label in entries[:8])
        found.append(_finding('ERROR', 'DURATION_MISMATCH',
                              f'The overall duration is not the same everywhere ({listed}). Use one duration '
                              f'in the tender response, the proposal sections and Planning.'))
    if (project is not None and project.effective_date and deal.submission_due_date
            and project.effective_date < deal.submission_due_date):
        found.append(_finding('ERROR', 'EFFECTIVE_DATE_BEFORE_SUBMISSION',
                              f'The Planning project {project.name} starts on {project.effective_date.isoformat()}, '
                              f'before the bid is due ({deal.submission_due_date.isoformat()}). Move the start '
                              f'after the submission date.'))
    for section in sections or []:
        blocks = section.get('blocks') or []
        label = section.get('title') or section.get('key')
        appendix = any(block.get('type') in ('part', 'heading')
                       and str(block.get('text') or '').strip().upper().startswith('APPENDIX II') for block in blocks)
        if appendix and not deliverable_packages(blocks):
            found.append(_finding('ERROR', 'DELIVERABLES_EMPTY',
                                  f'{label}: Appendix II has a title but lists no deliverables.', section.get('key')))
        numbers = [number for block in blocks if block.get('type') == 'table'
                   for number in blank_numbered_rows(block.get('rows'))]
        if numbers:
            found.append(_finding('ERROR', 'QUALIFICATION_BLANK_ROW',
                                  f"{label}: table row(s) {', '.join(numbers[:5])} are numbered but empty; fill or "
                                  f"delete them.", section.get('key')))
    return found


def live_blockers(actor, quote, latest):
    """Send-time Planning blockers for the latest version (`code:subject`), beyond its build findings.

    Only versions of the standard builder are checked; legacy versions keep their behaviour.
    """
    from .proposal_engine_service import TEMPLATE_VERSION

    if latest.content.get('template_version') != TEMPLATE_VERSION:
        return []
    project, issue = connected_planning(quote, actor)
    if issue == 'not_verified':
        return ['planning_not_verified']
    if project is None:
        return []
    content = latest.content
    built = {item.get('code') for item in content.get('build_findings') or [] if item.get('severity') == 'ERROR'}
    provenance = (content.get('build_meta') or {}).get('facts') or {}
    blockers = []
    for item in quality_findings(provenance=provenance, sections=content.get('sections') or [], project=project,
                                 deal=quote.deal):
        if item['code'] in PLANNING_CODES and item['code'] not in built:
            blockers.append(f"{item['code'].lower()}:{project.name[:120]}")
    return sorted(set(blockers))
