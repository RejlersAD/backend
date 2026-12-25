"""Kick-off meeting agenda built from the tender analysis RADAI already holds (no AI).

Every agenda fact keeps the file and page it came from. An item the analysis has no facts for says
so instead of guessing (RADAI_PROPOSAL_RULES §3). Item keys are stable, so notes and decisions
survive an agenda refresh.
"""
from __future__ import annotations

import re

MAX_FACTS = 8
MAX_TEXT = 400
NOT_FOUND = 'Not found in the tender analysis: confirm in the meeting.'
STRATEGY_PROMPT = ('Agree the proposal qualifications, scope assumptions, schedule basis and win themes. '
                   'Record each as a decision below.')
ITEMS = (
    ('overview', 'Tender overview'),
    ('scope', 'Scope of work and disciplines'),
    ('deliverables', 'Deliverables'),
    ('key_dates', 'Key dates'),
    ('submission', 'Submission requirements and client forms'),
    ('qualification', 'Qualification and evaluation requirements'),
    ('risks', 'Risks and concerns'),
    ('clarifications', 'Clarifications to raise'),
    ('strategy', 'Proposal qualifications and strategy'),
)
ITEM_KEYS = tuple(key for key, _ in ITEMS)
GAP_STATUSES = {'capability_gap': 'Capability gap', 'subcontract_needed': 'Subcontracting needed'}


STORED_PREFIX = re.compile(r'^[0-9a-f]{12}_')   # de-duplication prefix of stored analysis file names
OVERVIEW_MAX = 160


def _text(value):
    return ' '.join(str(value or '').split())


def _fact(text, source_file='', source_page=''):
    text = _text(text)
    if not text:
        return None
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1].rstrip() + '…'
    return {'text': text, 'source_file': STORED_PREFIX.sub('', _text(source_file))[:200],
            'source_page': _text(source_page)[:120]}


def _fragment(value):
    """Extraction pieces that are not a fact on their own: a sentence cut mid-way, a heading, a stub."""
    text = _text(value).lstrip('•*-– ')
    return (len(text.split()) < 3 or text[:1].islower()
            or not any(char.islower() for char in text))


def _cited(rows, label='', limit=None):
    """Project facts ({finding|value, source_file, source_page}) as agenda facts."""
    facts = []
    for row in rows or []:
        value = _text(row.get('finding') or row.get('value') or row.get('text'))
        if not value or (not label and _fragment(value)) or (label and value[:1].islower()):
            continue
        if limit and len(value) > limit:
            continue
        fact = _fact(f'{label}: {value}' if label else value, row.get('source_file'), row.get('source_page'))
        if fact:
            facts.append(fact)
    return facts


def _unique(facts):
    seen, result = set(), []
    for fact in facts:
        key = fact['text'].casefold()
        if fact and key not in seen:
            seen.add(key)
            result.append(fact)
    return result[:MAX_FACTS]


def _scope_source(scope):
    return f"Proposal tender scope v{scope['version']}" if scope else ''


def _facts_by_item(evaluation, scope, record):
    summary = evaluation.get('opportunity_summary') or {}
    project = summary.get('project_facts') or {}
    content = (scope or {}).get('content') or {}
    scope_source = _scope_source(scope)
    items = {key: [] for key in ITEM_KEYS}

    items['overview'] += [_fact(f'{label}: {value}', 'Opportunity record')
                          for label, value in record or () if _text(value)]
    for key, label in (('project_name', 'Project'), ('client', 'Client'), ('locations', 'Location'),
                       ('contract_type', 'Contract type'), ('commercial_model', 'Commercial model')):
        items['overview'] += _cited((project.get(key) or [])[:2], label, OVERVIEW_MAX)

    items['scope'] += [_fact(f"Scope package: {_text(row.get('title'))}", scope_source)
                       for row in content.get('scope_packages') or []]
    items['scope'] += _cited(project.get('scope'))
    disciplines = [row.get('name') for row in content.get('disciplines') or [] if row.get('name')]
    if disciplines:
        items['scope'].append(_fact('Disciplines: ' + ', '.join(disciplines), scope_source))
    items['scope'] += _cited(project.get('disciplines'), 'Discipline')

    for package in content.get('deliverables') or []:
        titles = [_text(item.get('title')) for item in package.get('items') or [] if _text(item.get('title'))]
        if titles:
            items['deliverables'].append(_fact(f"{_text(package.get('package')) or 'Deliverables'}: "
                                               + '; '.join(titles[:12]), scope_source))
    items['deliverables'] += _cited(project.get('deliverables'))

    items['key_dates'] += _cited(project.get('submission_details'), 'Submission')
    items['key_dates'] += _cited(project.get('clarification_deadline'), 'Clarification deadline')
    period = content.get('completion_period') or {}
    if period.get('text'):
        items['key_dates'].append(_fact(f"Completion period: {period['text']}", period.get('source'),
                                        period.get('location')))
    items['key_dates'] += _cited(project.get('timeline'), 'Timeline')

    special = (evaluation.get('scope_analysis') or {}).get('special_requirements') or []
    items['submission'] += [_fact(text, 'Opportunity analysis') for text in special if not _fragment(text)]

    for dimension in (evaluation.get('rejlers_review') or {}).get('dimensions') or []:
        if dimension.get('key') != 'qualification_compliance':
            continue
        for check in dimension.get('items') or []:
            for evidence in (check.get('evidence') or [])[:1]:
                items['qualification'].append(_fact(f"{check.get('label')}: {_text(evidence.get('text'))}",
                                                    evidence.get('source_file'), evidence.get('source_page')))

    items['risks'] += _cited(project.get('key_risks'), 'Risk')
    for row in (evaluation.get('capability_evidence') or {}).get('requirements') or []:
        label = GAP_STATUSES.get(row.get('status'))
        if label:
            items['risks'].append(_fact(f"{label}: {_text(row.get('requirement'))}", row.get('source_file'),
                                        row.get('source_page')))

    for row in evaluation.get('critical_clarifications') or []:
        evidence = (row.get('evidence') or [{}])[0] if row.get('evidence') else {}
        items['clarifications'].append(_fact(row.get('question') or row.get('why_material'),
                                             evidence.get('source_file'), evidence.get('source_page')))
    return {key: _unique([fact for fact in facts if fact]) for key, facts in items.items()}


def build_agenda(evaluation, scope=None, previous=None, record=None):
    """Agenda items in the fixed order. `scope`: {'version', 'content'} of the proposal's tender scope.

    `previous`: an earlier agenda whose notes are kept by item key. `record`: (label, value) pairs
    from the opportunity record itself, listed first under the tender overview.
    """
    notes = {item.get('key'): item.get('notes') or '' for item in previous or [] if isinstance(item, dict)}
    facts = _facts_by_item(evaluation or {}, scope, record)
    agenda = []
    for key, title in ITEMS:
        discussion = key == 'strategy'
        agenda.append({'key': key, 'title': title, 'kind': 'discussion' if discussion else 'tender',
                       'facts': [] if discussion else facts[key],
                       'empty_note': STRATEGY_PROMPT if discussion else ('' if facts[key] else NOT_FOUND),
                       'notes': notes.get(key, '')})
    return agenda
