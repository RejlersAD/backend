"""Qualification Statement in the Rejlers company form's layout (DEC-TP-001).

A qualification statement lists the Bidder's assumptions, exclusions and clarifications so the
client understands how the proposal's scope, schedule and price are to be read. Its frame is fixed
company wording from the proposal configuration: the RFT title and number, the compliance
sentence, a Technical and a Commercial Qualifications table and the signatory. The rows are:

- without AI: the approved Rejlers qualifications (`rules` in the configuration), each included
  only when the tender's own documents contain its trigger, or the opportunity record holds the
  value it states. Nothing is quoted as a placeholder and nothing is invented;
- with AI: qualifications the writer derives from cited tender excerpts, each kept only if it
  cites one; where the writer returns none for a table, the approved rules fill it.
"""
from __future__ import annotations

import re

from proposal_engine.qualifications import OPEN_ROW

from .technical_proposal_authoring import (_call, _open_points, _payload, _provider_failure, finding,
                                           package_register, select_excerpts)

DEFAULT_MAX_ROWS = {'technical': 4, 'commercial': 2}
MAX_SUBJECTS = 3
SIGNATURE_SPACE = 48  # points reserved for the handwritten signature below "Signed by:"
_ROW = {
    'type': 'object', 'additionalProperties': False,
    'required': ['reference', 'qualification', 'justification', 'citations'],
    'properties': {'reference': {'type': 'string'}, 'qualification': {'type': 'string'},
                   'justification': {'type': 'string'}, 'citations': {'type': 'array', 'items': {'type': 'string'}}},
}
SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['technical', 'commercial', 'open_points'],
    'properties': {'technical': {'type': 'array', 'items': _ROW}, 'commercial': {'type': 'array', 'items': _ROW},
                   'open_points': {'type': 'array', 'items': {'type': 'string'}}},
}
_CODE = re.compile(r'\b[A-Z]\d{4,6}[A-Z]?\b')


def _clean(text):
    return ' '.join(str(text or '').split())


def _limits(part):
    return {**DEFAULT_MAX_ROWS, **((part.get('layout') or {}).get('max_rows') or {})}


def _package_codes(pool):
    """Tender item id -> the project number of the scope package it belongs to ('P14460')."""
    codes = {}
    for entry in package_register(pool) or []:
        match = _CODE.search(f"{entry.get('code') or ''} {entry.get('key') or ''}")
        for item in entry.get('items') or []:
            if match:
                codes.setdefault(item['id'], match.group(0))
    return codes


def _project_code(item, codes):
    """The package project number of a tender item: its file name ('P14460B-30-...'), else its package."""
    path = str(item.get('source') or item.get('source_path') or '').replace('\\', '/')
    match = _CODE.search(path.rsplit('/', 1)[-1]) or _CODE.search(path)
    return match.group(0) if match else codes.get(item['id'])


def _document_reference(item):
    from proposal_engine.tender_fit import display_name
    name = display_name(item.get('source') or item.get('source_path'))
    name = re.sub(r'\s*\(Q-?\d{6}\)\s*$', '', name, flags=re.I)
    clause = re.search(r'clause\s+[\d.]+', str(item.get('location') or ''), re.I)
    return ', '.join(filter(None, (name, clause.group(0) if clause else '')))


def _fill(template, values):
    return re.sub(r'\{(\w+)\}', lambda match: str(values.get(match.group(1), '')), template or '')


def _subject_phrase(subjects):
    subjects = list(dict.fromkeys(subjects))[:MAX_SUBJECTS]
    return subjects[0] if len(subjects) == 1 else ', '.join(subjects[:-1]) + ' and ' + subjects[-1]


def rule_rows(part, pool, facts):
    """Approved qualifications that apply to this tender: {'technical': [...], 'commercial': [...]}."""
    limits = _limits(part)
    tender = [item for item in pool if item.get('kind') == 'tender' and item.get('primary')]
    codes = _package_codes(pool)
    packages = len(package_register(pool) or []) or ''
    rows = {'technical': [], 'commercial': []}
    for rule in part.get('rules') or []:
        table = rule.get('table', 'technical')
        values = {'packages': packages, 'project_duration_months': facts.get('project_duration_months') or ''}
        citations, subjects, references, texts = [], [], [], []
        if rule.get('requires'):
            if not facts.get(rule['requires']):
                continue
        else:
            pattern = re.compile(rule['trigger'], re.I | re.M)
            for item in tender:
                text = _clean(item.get('text'))
                match = pattern.search(text)
                if not match:
                    continue
                groups = match.groupdict()
                subject = _clean(groups.get('subject')).strip(' ,;')
                if 'subject' in groups and not subject:
                    continue
                if subject[:2].istitle():  # 'Existing plant's 3D model' -> 'existing plant's 3D model'
                    subject = subject[0].lower() + subject[1:]
                if subject:
                    subjects.append(subject)
                citations.append(item['id'])
                texts.append(text)
                code = _project_code(item, codes)
                references.append(f'Project No.: {code}' if code else _document_reference(item))
            if not citations:
                continue
        if subjects:
            values['subject'] = _subject_phrase(subjects)
        values['lump_sum'] = 'lump-sum ' if any(re.search(r'lump\s*-?\s*sum', text, re.I) for text in texts) else ''
        distinct = list(dict.fromkeys(references))
        # "Scope of Work" adds nothing next to "Scope of Work, clause 3"
        distinct = [ref for ref in distinct if not any(other != ref and other.startswith(ref + ', ') for other in distinct)]
        projects = [ref.split(': ', 1)[1] for ref in distinct if ref.startswith('Project No.: ')]
        if len(projects) == 1:
            values['package'] = f'Project No.: {projects[0]}'
        elif projects:   # the package numbers name the requirement; file names are not needed
            values['package'] = 'Project Nos.: ' + ', '.join(projects[:4]) + (' and others' if len(projects) > 4 else '')
        else:
            values['package'] = '; '.join(distinct[:2])
        if len(rows[table]) >= limits.get(table, DEFAULT_MAX_ROWS.get(table, 4)):
            continue
        rows[table].append({'reference': _fill(rule.get('reference'), values) or '-',
                            'qualification': _clean(_fill(rule.get('qualification'), values)),
                            'justification': _clean(_fill(rule.get('justification'), values)),
                            'citations': list(dict.fromkeys(citations))[:6], 'rule': rule.get('key')})
    return rows


def kick_off_rows(pool):
    """Qualifications decided and approved at the bid kick-off meeting (pool items of kind 'kom')."""
    rows = {'technical': [], 'commercial': []}
    for item in pool:
        table = item.get('kom_table') if item.get('kind') == 'kom' else ''
        text, justification = _clean(item.get('text')), _clean(item.get('justification'))
        if table in rows and text and justification:
            rows[table].append({'reference': _clean(item.get('reference'))[:200] or '-', 'qualification': text[:700],
                                'justification': justification[:250], 'citations': [item['id']]})
    return rows


def _with_kick_off(kick_off, rows, limit):
    """Kick-off qualifications first, then the other rows that still fit; rows citing only kick-off
    decisions are dropped as repeats of them."""
    kom_ids = {c for row in kick_off for c in row['citations']}
    others = [row for row in rows if not (row['citations'] and set(row['citations']) <= kom_ids)]
    return (kick_off + others)[:limit]


def _ai_rows(rows, allowed, limit):
    kept, dropped = [], 0
    for row in rows or []:
        citations = [value for value in row.get('citations') or [] if value in allowed]
        text, justification = _clean(row.get('qualification')), _clean(row.get('justification'))
        if not citations or not text or not justification or '[' in text:
            dropped += 1
            continue
        kept.append({'reference': _clean(row.get('reference'))[:200] or '-', 'qualification': text[:700],
                     'justification': justification[:250], 'citations': citations})
    return kept[:limit], dropped


def qualification_blocks(part, facts, config, technical, commercial):
    """(lead blocks above the heading, body blocks) in the approved layout around the table rows."""
    layout = part.get('layout') or {}
    company = config.get('company') or {}
    number = _clean(facts.get('rft_number')) or '[RFT number to be confirmed]'
    title = _clean(facts.get('rft_title') or facts.get('tender_title'))
    lead = [
        {'type': 'paragraph', 'text': f'RFT Title: {title}', 'citations': [],
         'runs': [{'text': 'RFT Title: ', 'bold': True}, {'text': title, 'bold': True}]},
        {'type': 'paragraph', 'text': f'RFT Number: {number}', 'citations': [],
         'runs': [{'text': 'RFT Number: ', 'bold': True}, {'text': number, 'bold': True}]},
    ]
    # Full compliance is never stated automatically (RADAI_PROPOSAL_RULES §7): with no
    # qualification found, each table has an open row for a person to complete or confirm.
    blocks = [{'type': 'paragraph', 'citations': [],
               'text': layout.get('compliance', '') + layout.get('exceptions', ':')}]
    columns = list(layout.get('columns') or ['No.', 'Ref. No.', 'Qualification', 'Justification'])
    for heading, rows in zip(layout.get('tables') or ['Technical Qualifications', 'Commercial Qualifications'],
                             (technical, commercial)):
        blocks.append({'type': 'paragraph', 'text': heading, 'citations': [], 'runs': [{'text': heading, 'bold': True}]})
        printed = [[f'{index}.', row['reference'], row['qualification'], row['justification']]
                   for index, row in enumerate(rows, 1)] or [list(OPEN_ROW)]
        blocks.append({'type': 'table', 'text': '', 'columns': columns, 'header_fill': '', 'header_align': 'center',
                       'column_shares': list(layout.get('column_shares') or [8, 20, 47, 25]),
                       'caption_rows': [f'RFT No: {number}', f'RFT Title: {title}'],
                       'rows': printed,
                       'citations': sorted({c for row in rows for c in row['citations']})})
    signatory_title = company.get('signatory_title') or []
    if isinstance(signatory_title, str):
        signatory_title = [signatory_title]
    # Keep the signing prompt with the qualification content. The writable signature space belongs
    # below "Signed by:", not above a signatory block anchored to the bottom of the page.
    blocks.append({'type': 'paragraph', 'text': layout.get('signed_by', 'Signed by:'), 'citations': [],
                   'space_before': 12})
    blocks.append({'type': 'paragraph', 'citations': [], 'align': 'left', 'space_before': SIGNATURE_SPACE,
                   'text': '\n'.join(filter(None, [f"Name: {company.get('signatory', '')}",
                                                   'Title: ' + ', '.join(signatory_title),
                                                   company.get('name', '')]))})
    return lead, blocks


def _result(part, facts, config, technical, commercial, findings, kick_off=None):
    if kick_off and (kick_off['technical'] or kick_off['commercial']):
        limits = _limits(part)
        technical = _with_kick_off(kick_off['technical'], technical, limits['technical'])
        commercial = _with_kick_off(kick_off['commercial'], commercial, limits['commercial'])
        findings = findings + [finding('INFO', 'KOM_QUALIFICATIONS_USED', (
            f"{part['heading']}: {len(kick_off['technical']) + len(kick_off['commercial'])} qualification(s) "
            'from the approved bid kick-off meeting'))]
        over = sum(max(0, len(kick_off[table]) - limits[table]) for table in ('technical', 'commercial'))
        if over:
            findings.append(finding('WARN', 'KOM_QUALIFICATIONS_OVER_LIMIT', (
                f"{part['heading']}: {over} kick-off qualification(s) do not fit the one-page table and were "
                'left out; shorten the list in the kick-off meeting')))
    lead, blocks = qualification_blocks(part, facts, config, technical, commercial)
    cited = {c for row in technical + commercial for c in row['citations']}
    return {'lead_blocks': lead, 'blocks': blocks, 'cited': cited, 'findings': findings}


def _rule_findings(part, facts, label):
    findings = []
    for rule in part.get('rules') or []:
        if rule.get('requires') and not facts.get(rule['requires']):
            findings.append(finding('WARN', 'QUALIFICATION_INPUT_MISSING',
                                    f"{label}: the '{rule['key']}' qualification needs the opportunity's "
                                    f"{rule['requires'].replace('_', ' ')}; record it and regenerate"))
    return findings


def draft_qualification(part, pool, standard, facts, config, reviewer_note=''):
    """Draft the qualification statement part. Returns {'lead_blocks', 'blocks', 'cited', 'findings'}."""
    label = part['heading']
    rules = rule_rows(part, pool, facts)
    kick_off = kick_off_rows(pool)
    findings = _rule_findings(part, facts, label)
    if (config.get('author') or {}).get('mode') == 'deterministic':
        findings.append(finding('INFO', 'DRAFTED_WITHOUT_AI', f'{label}: approved Rejlers qualifications that '
                                                              f'apply to this tender (no AI)'))
        return _result(part, facts, config, rules['technical'], rules['commercial'], findings, kick_off)
    limits = _limits(part)
    excerpts = select_excerpts(part, [item for item in pool if item.get('primary')] or pool, standard,
                               config['author']['excerpt_budget_bytes'])
    if not excerpts:
        return _result(part, facts, config, rules['technical'], rules['commercial'], findings, kick_off)
    style = '\n'.join(filter(None, (config['author']['style'], config['author'].get('rules'))))
    result = _call(_payload(facts, part, excerpts, reviewer_note), SCHEMA,
                   f"{style}\n{part['guidance']}", stop=facts.get('_provider_stop'))
    if result.get('status') != 'completed':
        return {'blocks': [], 'cited': set(), 'provider_failed': _provider_failure(result),
                'findings': [finding('ERROR', 'SECTION_NOT_DRAFTED',
                                     f"{label}: could not be drafted ({result.get('error_code') or 'provider unavailable'})")]}
    allowed = {item['id'] for item in excerpts}
    proposal = result.get('proposal') or {}
    technical, dropped_t = _ai_rows(proposal.get('technical'), allowed, limits['technical'])
    commercial, dropped_c = _ai_rows(proposal.get('commercial'), allowed, limits['commercial'])
    if dropped_t + dropped_c:
        findings.append(finding('WARN', 'UNSUPPORTED_STATEMENT_REMOVED',
                                f'{label}: {dropped_t + dropped_c} qualification(s) without a tender source '
                                f'or justification were removed'))
    findings.extend(_open_points(label, proposal.get('open_points')))
    return _result(part, facts, config, technical or rules['technical'], commercial or rules['commercial'], findings,
                   kick_off)
