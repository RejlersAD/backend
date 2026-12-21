"""AI writer for tailored sections (DEC-TP-004, AI mode; RADAI_PROPOSAL_RULES §5, §7, §11, §14).

The no-AI writer drafts every section first (tailored_authoring.tailored_section). In AI mode each
part of an authored section is then rewritten by the AI writer, which is given:

- the part's requirements (the tender requirements catalogued for the item) and instructions,
- the related tender text (excerpts of the selected tender documents),
- the company facts (company configuration and the tender values: client, packages, durations),
- the method (the method library entry for the tender's work types),
- the no-AI draft, whose fact blocks (tables, scope lists) are kept word for word.

Its answer is checked before it is used:

- invented facts: a sentence naming a number, an acronym or a proper name found nowhere in what
  the writer was given is removed;
- copied text: a sentence sharing ten or more consecutive words with the tender is removed;
- missing answers: a requirement counts as answered only where the writer's sentence really
  responds to it (proposal_engine.response_check); the rest stay "Needs checking".

When the provider fails, or too much of the answer is removed, the part keeps its no-AI draft and
the build lists the sections written in no-AI mode.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor

from proposal_engine.response_check import responds, sentences, terms, unit_stems

from .technical_proposal_authoring import _call, _open_points, finding, select_excerpts

_TEXT = {'type': 'string'}
SCHEMA = {
    'type': 'object', 'additionalProperties': False, 'required': ['blocks', 'answers', 'open_points'],
    'properties': {
        'blocks': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['type', 'text', 'items'],
            'properties': {'type': {'type': 'string', 'enum': ['heading', 'paragraph', 'bullets', 'keep']},
                           'text': _TEXT, 'items': {'type': 'array', 'items': _TEXT}}}},
        'answers': {'type': 'array', 'items': {
            'type': 'object', 'additionalProperties': False, 'required': ['requirement_id', 'response'],
            'properties': {'requirement_id': _TEXT, 'response': _TEXT}}},
        'open_points': {'type': 'array', 'items': _TEXT},
    },
}
INSTRUCTIONS = """You write one part of a technical proposal by {company} in answer to a tender.
Rules:
1. Respond to every requirement in "requirements": say what {company} will do, how, and what it delivers.
   For each requirement you answer, return in "answers" its id and the exact sentence of your text that answers it.
2. Use only the facts in "company", "tender", "method" and "draft". Never invent names, numbers, dates,
   durations, standards, certificates, projects, clients or staff. Where a needed fact is missing, write
   [Insert <the missing fact>] and add an open point.
3. Never copy tender sentences: restate what is asked as {company}'s commitment in your own words.
4. The draft's fixed blocks (ids K1, K2, ...) hold facts: place each one with a block of type "keep" whose
   text is its id, where it fits. Do not rewrite their content. Do not repeat what they say in prose.
5. Write only proposal text the client reads: no notes to the reviewer, file names, approval marks,
   source references, quotations or remarks about this draft.
6. Headings: short, not repeating the part heading. Third person ("{company} will ..."), plain precise
   English, at most {words} words of prose."""
MAX_REQUIREMENTS = 20
EXCERPT_BUDGET = 6000
MAX_WORDS = 700
MAX_WORKERS = 4
MAX_REMOVED_SHARE = 0.4   # more removed than this: the no-AI draft is kept
COPY_WORDS = 10
NUMBER = re.compile(r'\b\d[\d,.]*\b')
ACRONYM = re.compile(r'\b[A-Z][A-Z0-9&\-]{1,}[A-Z0-9]\b')
NAME = re.compile(r'(?<![.!?]\s)(?<!^)\b[A-Z][a-z]+(?:\s+(?:of\s+|and\s+)?[A-Z][a-z]+)+\b')
METHOD_KEYS = ('title', 'purpose', 'steps', 'deliverables', 'roles', 'qa', 'checks', 'hse', 'document_control',
               'communication', 'risks', 'review_process', 'assumptions', 'exclusions')


def _words(text):
    return re.findall(r'[a-z0-9]+', str(text or '').casefold())


def shingles(text, size=COPY_WORDS):
    words = _words(text)
    return {' '.join(words[i:i + size]) for i in range(max(0, len(words) - size + 1))}


def invented(sentence, corpus):
    """The numbers, acronyms and proper names of a sentence that nothing the writer was given holds."""
    text = re.sub(r'\[Insert[^\]]*\]', '', sentence)
    tokens = NUMBER.findall(text) + ACRONYM.findall(text) + NAME.findall(text)
    return [token for token in tokens if token.casefold().strip('.,') not in corpus]


def _segments(blocks):
    """[[block]]: the section's blocks cut at each part heading (one segment without parts)."""
    out = []
    for block in blocks:
        if block.get('type') == 'part' or not out:
            out.append([])
        out[-1].append(block)
    return out


def _fixed(block):
    """Blocks the AI writer keeps word for word: tables and the scope lists read from the tender."""
    return block.get('type') in ('table', 'figure', 'page_break') or bool(block.get('answers')) \
        or block.get('internal_only') or block.get('source') == 'client_form'


def _writable(segment):
    """A part the AI writer may rewrite: prose of Rejlers' own, not a confirmation or a cross-reference."""
    prose = [b for b in segment if b.get('type') in ('paragraph', 'bullets') and not _fixed(b)]
    texts = ' '.join(str(b.get('text') or '') for b in prose)
    return bool(prose) and 'Confirmation:' not in texts and not all(
        re.match(r"\s*For Rejlers' .{0,60}see item", str(b.get('text') or '')) for b in prose)


def _draft_view(segment):
    view, fixed = [], {}
    for block in segment:
        if block.get('type') == 'part':
            continue
        if _fixed(block):
            key = f'K{len(fixed) + 1}'
            fixed[key] = block
            rows = [' | '.join(str(c) for c in row) for row in (block.get('rows') or [])[:12]]
            view.append({'id': key, 'type': block.get('type'), 'text': block.get('text') or '',
                         'items': block.get('items') or [], 'columns': block.get('columns') or [], 'rows': rows})
        else:
            view.append({'type': block.get('type'), 'text': block.get('text') or '', 'items': block.get('items') or []})
    return view, fixed


def _part_requirements(section, heading, segment, requirements):
    """The tender requirements this part answers: those catalogued for the item; otherwise those
    whose subject the part's heading and draft take up most."""
    mine = [r for r in requirements if section['key'] in (r.get('suggested_sections') or [])]
    if not mine:
        words = unit_stems(' '.join([heading, str((section.get('rft') or {}).get('instructions') or '')]
                                    + [str(b.get('text') or '') for b in segment]))
        scored = []
        for row in requirements:
            wanted = terms(row.get('requirement_text'))
            overlap = len(set(wanted) & words)
            if wanted and overlap >= 2:
                scored.append((-overlap, row['id'], row))
        mine = [row for _, _, row in sorted(scored, key=lambda item: item[:2])]
    mine.sort(key=lambda r: (r.get('applicability') != 'mandatory', r['id']))
    return mine[:MAX_REQUIREMENTS]


def _company(cfg):
    company = cfg.get('company') or {}
    return {key: value for key, value in company.items() if isinstance(value, (str, int, float))
            or (isinstance(value, dict) and all(isinstance(v, (str, int, float)) for v in value.values()))}


def _tender(values):
    keep = ('client', 'duration', 'sites', 'review_period', 'software', 'work_order', 'quantities')
    out = {key: values.get(key) for key in keep if values.get(key)}
    out['packages'] = [{'number': p.get('number'), 'title': p.get('title'), 'duration': p.get('duration')}
                       for p in values.get('packages') or []]
    return out


def _method(method):
    return {key: method.get(key) for key in METHOD_KEYS if method.get(key)}


def _clean(raw, fixed, corpus, tender_shingles):
    """(blocks, removed, total) of the writer's answer: invented and copied sentences removed, fixed
    blocks placed where the writer put them (the rest after its text)."""
    blocks, removed, total, placed = [], 0, 0, set()

    def keep(sentence):
        nonlocal removed, total
        total += 1
        if invented(sentence, corpus) or shingles(sentence) & tender_shingles:
            removed += 1
            return False
        return True

    for block in raw or []:
        kind, text = block.get('type'), ' '.join(str(block.get('text') or '').split())
        if kind == 'keep':
            key = text.strip().upper()
            if key in fixed and key not in placed:
                placed.add(key)
                blocks.append(fixed[key])
            continue
        if kind == 'heading':
            if text and len(text) <= 120 and not invented(text, corpus):
                blocks.append({'type': 'heading', 'level': 3, 'text': text})
            continue
        if kind == 'paragraph':
            kept = [s for s in sentences(text) if keep(s)]
            if kept:
                blocks.append({'type': 'paragraph', 'text': ' '.join(kept), 'citations': [], 'source': 'ai'})
            continue
        if kind == 'bullets':
            items = [' '.join(str(item).split()) for item in block.get('items') or []]
            items = [item for item in items if item and keep(item)]
            if items:
                lead = text if text and not invented(text, corpus) else ''
                blocks.append({'type': 'bullets', 'text': lead, 'items': items, 'citations': [], 'source': 'ai'})
    blocks += [block for key, block in fixed.items() if key not in placed]
    return blocks, removed, total


def _answered(blocks, answers, given):
    """Attach to each block the requirements its text really responds to (the writer's claimed
    answers, verified); returns the ids answered."""
    by_id = {row['id']: row for row in given}
    done = set()
    for answer in answers or []:
        rid, response = str(answer.get('requirement_id') or ''), ' '.join(str(answer.get('response') or '').split())
        row = by_id.get(rid)
        if not row or not response:
            continue
        key = re.sub(r'\W', '', response.casefold())
        for block in blocks:
            if block.get('source') != 'ai':
                continue
            text = ' '.join([str(block.get('text') or ''), *[str(i) for i in block.get('items') or []]])
            if key and key in re.sub(r'\W', '', text.casefold()) and responds(row.get('requirement_text'), response):
                block['answers'] = list(dict.fromkeys([*(block.get('answers') or []), rid]))
                done.add(rid)
                break
    return done


def write_part(section, heading, segment, context):
    """(blocks, findings, status) for one part: status 'ai', 'fallback' or 'provider_failed'."""
    company = context['company_name']
    given = _part_requirements(section, heading, segment, context['requirements'])
    keywords = [w for row in given for w in _words(' '.join(terms(row.get('requirement_text'))))][:30]
    excerpts = select_excerpts({'heading': f"{section['title']} {heading}", 'keywords': keywords,
                                'categories': ['technical']}, context['pool'], [], EXCERPT_BUDGET)
    view, fixed = _draft_view(segment)
    payload = {
        'part': {'item': section.get('number') or '', 'section': section['title'], 'heading': heading,
                 'tender_instructions': str((section.get('rft') or {}).get('instructions') or '')[:1500]},
        'requirements': [{'id': row['id'], 'text': str(row.get('requirement_text') or '')[:700]} for row in given],
        'tender_excerpts': [{'text': item['text']} for item in excerpts],
        'company': context['company'], 'tender': context['tender'], 'method': context['method'], 'draft': view,
    }
    instructions = INSTRUCTIONS.format(company=company, words=MAX_WORDS)
    result = _call(payload, SCHEMA, instructions, context['stop'])
    label = f"{section['title']} – {heading}" if heading != section['title'] else section['title']
    if result.get('status') != 'completed' or not isinstance(result.get('proposal'), dict):
        return segment, [], 'provider_failed'
    data = result['proposal']
    tender_text = ' '.join([row['text'] for row in payload['requirements']] + [item['text'] for item in excerpts])
    corpus = json.dumps({key: payload[key] for key in ('company', 'tender', 'method', 'draft', 'part')},
                        ensure_ascii=False).casefold() + ' ' + tender_text.casefold() + ' ' + company.casefold()
    blocks, removed, total = _clean(data.get('blocks'), fixed, corpus, context['tender_shingles'])
    prose = [b for b in blocks if b.get('source') == 'ai']
    if not prose or (total and removed / total > MAX_REMOVED_SHARE):
        return segment, [finding('INFO', 'AI_PART_REJECTED',
                                 f'{label}: the AI text failed the checks ({removed} of {total} sentences named '
                                 f'facts not in the tender or company data, or copied the tender); the no-AI '
                                 f'draft is kept.')], 'fallback'
    findings = []
    if removed:
        findings.append(finding('INFO', 'AI_SENTENCES_REMOVED',
                                f'{label}: {removed} AI sentence(s) were removed: they named facts not in the '
                                f'tender or company data, or copied the tender.'))
    done = _answered(blocks, data.get('answers'), given)
    missing = [row['id'] for row in given if row['id'] not in done]
    if missing:
        findings.append(finding('WARN', 'AI_ANSWER_MISSING',
                                f"{label}: {len(missing)} of {len(given)} requirement(s) given to the AI writer have "
                                f"no responding sentence and show as Needs checking ({', '.join(missing[:6])}"
                                f"{'…' if len(missing) > 6 else ''})."))
    findings += _open_points(label, data.get('open_points'))
    head = [b for b in segment if b.get('type') == 'part']
    return head + blocks, findings, 'ai'


def context_for(requirements, pool, facts, cfg, analysis, stop):
    from .tailored_authoring import method_for, tender_values

    values = tender_values(analysis, facts)
    tender_text = ' '.join(str(row.get('requirement_text') or '') for row in requirements) + ' ' + ' '.join(
        str(item.get('text') or '') for item in pool)
    return {'requirements': requirements, 'pool': pool, 'stop': stop,
            'company_name': (cfg.get('company') or {}).get('name') or 'Rejlers',
            'company': _company(cfg), 'tender': _tender(values), 'method': _method(method_for(analysis)),
            'tender_shingles': shingles(tender_text)}


def ai_section(section, outcome, context):
    """The section's no-AI outcome rewritten part by part by the AI writer. Adds 'ai_parts',
    'ai_failed' and 'ai_fallback' (True when any part kept its no-AI draft)."""
    segments = _segments(outcome['blocks'])
    jobs = [(i, seg) for i, seg in enumerate(segments) if _writable(seg)]
    if not jobs:
        return {**outcome, 'ai_parts': 0, 'ai_failed': 0, 'ai_fallback': False}

    def run(item):
        index, segment = item
        heading = next((b.get('text') for b in segment if b.get('type') == 'part'), section['title'])
        return index, write_part(section, heading, segment, context)

    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(jobs))) as pool:
        results = dict(pool.map(run, jobs))
    findings, failed, fallback = list(outcome['findings']), 0, False
    for index, (blocks, extra, status) in results.items():
        segments[index] = blocks
        findings += extra
        failed += status == 'provider_failed'
        fallback |= status != 'ai'
    blocks = [block for segment in segments for block in segment]
    if blocks and outcome['blocks'] and outcome['blocks'][0].get('draft_mark'):
        blocks[0] = {**blocks[0], 'draft_mark': True}   # engineer approval stays recorded (never printed)
    return {**outcome, 'blocks': blocks, 'findings': findings, 'ai_parts': len(jobs), 'ai_failed': failed,
            'ai_fallback': fallback}
