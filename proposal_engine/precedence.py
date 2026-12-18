"""Tender Bulletin precedence for technical proposals (DEC-TP-001, Thomas specification gap 1).

Shared by the Django authored mode (apps/sales) and the offline engine; no Django imports.

Where a Tender Bulletin (TB), addendum or clarification changes the Request for Tender or a
Scope of Work, the latest applicable document prevails. This module is pure: it ranks tender
documents, removes requirements a bulletin explicitly replaces, and reports every amendment
it could not tie to exactly one earlier document so a proposal engineer resolves it. Nothing
is applied on a guess.
"""
from __future__ import annotations

import re
from datetime import datetime

# Issue-date signal, as in apps/sales/evidence/revision_detector.py (the engine does not import apps).
_DATE = re.compile(r'\b(?:issued|issue date|dated|date)\s*[:#-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{4}|'
                   r'\d{1,2}\s+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{4})\b', re.I)


def _issue_date(path, text):
    match = _DATE.search(f'{path}\n{(text or "")[:12000]}')
    if not match:
        return ''
    for pattern in ('%Y-%m-%d', '%d/%m/%Y', '%d-%m-%Y', '%d %B %Y', '%d %b %Y'):
        try:
            return datetime.strptime(match.group(1), pattern).date().isoformat()
        except ValueError:
            pass
    return ''

# Highest authority first. The tier is decided by the document's path (ADNOC packages keep
# bulletins in folders such as "03_TBs/TB-02/"), then by its name.
BULLETIN = re.compile(r'(?:^|[/\\\s_\-])(?:TB[\s_\-]*\d{1,3}|TBs?)(?=$|[/\\\s_\-.])|tender\s+bulletin|bulletin|'
                      r'addend(?:um|a)|corrigendum|amendment', re.I)
CLARIFICATION = re.compile(r'clarification|technical\s+quer|(?:^|[/\\\s_\-])TQ[\s_\-]*\d|(?:^|[/\\\s_\-])TCs?(?=[/\\])', re.I)
SCOPE = re.compile(r'terms of reference|\btor\b|scope of work|\bsow\b', re.I)
RFT = re.compile(r'request for tender|\brft\b', re.I)
_NUMBER = re.compile(r'(?:\bTB|tender\s+bulletin(?:\s+form)?|bulletin|addendum|corrigendum|amendment)'
                     r'[\s_\-]*(?:no\.?|#)?\s*(\d{1,3})(?!\d)', re.I)

TIER_LABELS = {4: 'Tender Bulletin', 3: 'Clarification', 2: 'Scope of Work', 1: 'Tender document', 0: 'Request for Tender'}


def source_rank(path, text=''):
    """Authority of one tender document: {'tier', 'number', 'date', 'label'}.

    tier 4 bulletin/addendum, 3 clarification/TQ, 2 SOW/TOR, 1 other tender document, 0 RFT.
    The RFT ranks lowest because every later document can change it.
    """
    path = str(path or '')
    if BULLETIN.search(path):
        tier = 4
    elif CLARIFICATION.search(path):
        tier = 3
    elif SCOPE.search(path):
        tier = 2
    elif RFT.search(path):
        tier = 0
    else:
        tier = 1
    number = 0
    if tier in (3, 4):
        found = [int(value) for value in _NUMBER.findall(path)]
        if not found and tier == 4 and text:
            match = _NUMBER.search(text[:4000])
            found = [int(match.group(1))] if match else []
        number = found[-1] if found else 0
    date = _issue_date(path, text) if tier in (3, 4) else ''
    label = TIER_LABELS[tier] + (f' {number}' if number else '')
    return {'tier': tier, 'number': number, 'date': date, 'label': label}


QUERY = re.compile(r'\b(?:bidder|tenderer|supplier|contractor)(?:[’\']s)?\s+(?:query|queries|questions?|clarifications?)\b', re.I)
REPLY = re.compile(r'\b(?:responses?|answers?|replies|reply)\b', re.I)


def clarification_chunks(pdf):
    """Replace dedicated Q&A pages with client answers, retaining row/page provenance.

    Do not infer the answer from flattened reading order. A merged body cell can
    start before its heading column; its physical span determines the mapping.
    """
    chunks, previous = [], None
    for page in pdf:
        text = page.get_text()
        location = f'Page {page.number + 1}'
        if not QUERY.search(text) or not REPLY.search(text):
            chunks.append({'location': location, 'text': text})
            previous = None
            continue
        bounds = []
        for table in page.find_tables().tables:
            rows = table.extract()
            if not rows:
                continue
            headers = [' '.join((c or '').split()) for c in rows[0]]
            questions = [i for i, h in enumerate(headers) if QUERY.search(h)]
            replies = [i for i, h in enumerate(headers) if REPLY.search(h) and not re.search(
                r'\b(?:bidder|tenderer|supplier|contractor)\b', h, re.I)]
            if len(questions) != 1 or len(replies) != 1 or questions == replies:
                continue
            bounds.append(table.bbox)
            for row in rows[1:]:
                def cell(index):
                    return next((i for i in range(index, -1, -1) if row[i] is not None), -1)

                q, a = cell(questions[0]), cell(replies[0])
                if min(q, a) < 0 or q == a or not (row[a] or '').strip():
                    return []
                serial = next((s.strip() for s in row[:min(q, a)] if s and s.strip()), '')
                answer = ' '.join(row[a].split())
                if not serial and min(q, a) and previous and previous['page'] == page.number:
                    previous['text'] += ' ' + answer
                    previous['location'] += f' to {location}'
                    continue
                previous = {'location': f'{location}, response {serial or len(chunks) + 1}',
                            'page': page.number + 1, 'text': answer, 'client_answer': True}
                chunks.append(previous)
        if not bounds:
            return []
        outside = '\n'.join(block[4] for block in page.get_text('blocks')
                            if not any(block[0] < x1 and block[2] > x0 and block[1] < y1 and block[3] > y0
                                       for x0, y0, x1, y1 in bounds))
        if outside.strip():
            chunks.append({'location': location, 'text': outside})
    return chunks if any(c.get('client_answer') for c in chunks) else []


def sort_key(rank):
    """Sorts the highest authority first: latest bulletin, clarifications, SOW, others, RFT."""
    return (-rank['tier'], -rank['number'], tuple(-ord(ch) for ch in rank['date']))


def _path(source):
    return source.get('source_path') or source.get('source_name') or ''


def _text(source):
    return ''.join(str(chunk.get('text') or '') for chunk in source.get('chunks') or [] if isinstance(chunk, dict))


def rank_sources(sources):
    """source_id -> rank, plus the path of each source."""
    ranks = {}
    for source in sources:
        rank = source_rank(_path(source), _text(source)[:12000])
        rank['path'] = _path(source)
        ranks[source.get('source_id')] = rank
    return ranks


def apply_precedence(requirements, amendments, sources):
    """Split requirements into active and superseded; describe every amendment.

    A requirement is superseded only when a higher-ranked document says its clause "is
    replaced" and the clause is found in exactly one other document. Amended requirements
    stay active and carry the amending document. Ambiguous or unmatched amendments become
    review findings. Returns {'active', 'superseded', 'amendments', 'findings', 'bulletins'}.
    """
    ranks = rank_sources(sources)
    default = {'tier': 1, 'number': 0, 'date': '', 'label': TIER_LABELS[1], 'path': ''}
    by_id = {}
    for requirement in requirements:
        rank = ranks.get(requirement.get('source_id')) or dict(default, path=requirement.get('source_file') or '')
        requirement['source_path'] = rank['path'] or requirement.get('source_file') or ''
        requirement['authority'] = rank['label']
        requirement['authority_tier'] = rank['tier']
        if requirement.get('client_answer'):
            requirement['authority_rank'] = {key: rank[key] for key in ('tier', 'number', 'date')}
        by_id[requirement['id']] = requirement

    described, findings, superseded_ids = [], [], set()
    for amendment in amendments:
        rank = ranks.get(amendment.get('source_id')) or default
        linked = [by_id[rid] for rid in amendment.get('linked_requirement_ids') or [] if rid in by_id]
        # A document cannot override one of equal or higher authority.
        older = [item for item in linked if sort_key(ranks.get(item.get('source_id')) or default) > sort_key(rank)]
        status = amendment.get('resolution_status') or 'unmatched'
        applied = status == 'matched_unique_source' and bool(older) and len(older) == len(linked)
        entry = dict(amendment, source_path=rank['path'], authority=rank['label'], applied=applied,
                     affected_sources=sorted({item.get('source_file') or '' for item in linked}))
        described.append(entry)
        clause = amendment.get('clause_location') or '?'
        verb = 'replaces' if amendment.get('action') == 'replaces' else 'amends'
        if applied:
            for item in older:
                if amendment.get('action') == 'replaces':
                    superseded_ids.add(item['id'])
                    item.setdefault('superseded_by_authority', []).append(rank['label'])
                else:
                    item.setdefault('amended_by_authority', []).append(rank['label'])
            continue
        if status == 'ambiguous':
            reason = (f"clause {clause} appears in more than one earlier document "
                      f"({', '.join(entry['affected_sources'])})")
        elif linked and not older:
            reason = f'clause {clause} is in a document of equal or higher authority'
        else:
            reason = f'clause {clause} was not found in the selected tender documents'
        findings.append({'severity': 'WARN', 'code': 'TB_AMENDMENT_UNRESOLVED',
                         'message': f"{rank['label']} ({rank['path']}) {verb} {reason}; confirm which "
                                    f"requirement it changes before submission.",
                         'amendment_id': amendment.get('id')})

    active = [item for item in requirements if item['id'] not in superseded_ids]
    superseded = [item for item in requirements if item['id'] in superseded_ids]
    active.sort(key=lambda item: sort_key(ranks.get(item.get('source_id')) or default))   # stable
    bulletins = sorted({(rank['label'], rank['path']) for rank in ranks.values() if rank['tier'] == 4},
                       key=lambda pair: pair[1])
    if superseded:
        findings.append({'severity': 'INFO', 'code': 'TB_REQUIREMENTS_SUPERSEDED',
                         'message': f'{len(superseded)} tender requirement(s) replaced by a later Tender Bulletin '
                                    f'are excluded from the compliance matrix and drafting.'})
    return {'active': active, 'superseded': superseded, 'amendments': described, 'findings': findings,
            'bulletins': [{'authority': label, 'path': path} for label, path in bulletins]}


def fact_order(pool):
    """Fact candidates: latest bulletin first, then the RFT, then the other tender documents.

    A bulletin that restates a fact (closing date, validity) changes it; the RFT still comes
    before SOWs and attachments, which quote other projects' references.
    """
    def key(item):
        rank = item.get('rank') or source_rank(item.get('source_path') or item.get('source') or '')
        group = 0 if rank['tier'] == 4 else 1 if rank['tier'] == 0 else 2
        return (group, -rank['number'], not item.get('primary'), not item.get('requirement'))
    return sorted(pool, key=key)
