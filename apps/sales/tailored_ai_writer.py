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
- missing answers: a requirement counts as answered only where the writer's sentence answers it with
  substance (proposal_engine.response_check.assess); the rest show for review.

Every requirement of a part is sent, in batches; each requirement carries the method lines that apply
to it (proposal_engine.method_match). When the provider fails on any batch, or too much of the answer
is removed, the part keeps its no-AI draft and the build lists the sections written in no-AI mode.
"""
import json
import re
from concurrent.futures import ThreadPoolExecutor

from proposal_engine.response_check import sentences, terms, unit_stems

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
1. Respond to every requirement in "requirements". Give what its type needs, and only that:
   a work activity: how {company} performs it and what it produces (and the check, where one applies);
   a deliverable or format rule: the output and its check; reporting or meetings: when and what they cover;
   personnel: the responsible role and its qualification; HSE or site rules: the arrangement; a simple
   administrative rule: a short commitment. Build the how, who and output from the requirement's "method"
   lines where given. For each requirement you answer, return in "answers" its id and the exact sentence
   of your text that answers it.
2. Use only the facts in "company", "tender", "method", the requirements' "method" lines and "draft".
   Never invent names, numbers, dates, durations, standards, certificates, projects, clients or staff.
   Where a needed fact is missing, write [Insert <the missing fact>] and add an open point.
3. Never copy tender sentences: restate what is asked as {company}'s commitment in your own words.
4. The draft's fixed blocks (ids K1, K2, ...) hold facts: place each one with a block of type "keep" whose
   text is its id, where it fits. Do not rewrite their content. Do not repeat what they say in prose.
5. Write only proposal text the client reads: no notes to the reviewer, file names, approval marks,
   source references, quotations or remarks about this draft.
6. Headings: short, not repeating the part heading. Third person ("{company} will ..."), plain precise
   English, at most {words} words of prose.
7. Do not aim for a page count. The length follows the size of the scope and the tender. Complete content
   is the priority: no filler, and no required content cut to save space.{continuation}"""
CONTINUATION = """
8. This continues a part already written ("earlier_text"): answer only the requirements given here, in
   new blocks that follow the earlier text. Do not repeat or restate the earlier text."""
BATCH_SIZE = 20          # requirements per call; every requirement of a part is sent, in batches
EXCERPT_BUDGET = 6000
BASE_WORDS = 400         # prose allowed per call grows with the requirements it answers
WORDS_PER_REQUIREMENT = 40
MAX_WORDS = 1200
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
    return mine


def words_for(count):
    """The prose limit of one call answering `count` requirements."""
    return min(MAX_WORDS, BASE_WORDS + WORDS_PER_REQUIREMENT * count)


def batches(rows, size=BATCH_SIZE):
    """Every requirement, in batches of `size` (at least one batch, so a part with none is still written)."""
    return [rows[i:i + size] for i in range(0, len(rows), size)] or [[]]


def requirement_lines(rows, context):
    """[{'id', 'text', 'type', 'method'}]: each requirement with the method lines that apply to it
    (method_match), so the writer explains how, who and output from the company's own method."""
    from proposal_engine.method_match import match, substance

    out = []
    for row in rows:
        text = str(row.get('requirement_text') or '')
        found = match(text, context.get('elements') or [], context.get('party') or ())
        out.append({'id': row['id'], 'text': text[:700], 'type': found['type'],
                    'method': [substance(element) for element in found['elements'].values()]})
    return out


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


def _answered(blocks, answers, given, party=()):
    """Attach to each block the requirements its text really answers: the writer's claim is checked on
    the substance of the claimed sentence (response_check.assess) and must be in the block; a claim
    alone is never evidence. Returns the ids answered."""
    from proposal_engine.response_check import ANSWERED, assess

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
            if key and key in re.sub(r'\W', '', text.casefold()) and \
                    assess(row.get('requirement_text'), response, party) == ANSWERED:
                block['answers'] = list(dict.fromkeys([*(block.get('answers') or []), rid]))
                done.add(rid)
                break
    return done


def write_part(section, heading, segment, context):
    """(blocks, findings, status) for one part: status 'ai', 'fallback' or 'provider_failed'. Every
    requirement of the part is sent, in batches; the first call rewrites the draft, each further call
    answers its own requirements after the text already written. One failed or rejected call keeps the
    whole part's no-AI draft."""
    company = context['company_name']
    given = _part_requirements(section, heading, segment, context['requirements'])
    keywords = [w for row in given for w in _words(' '.join(terms(row.get('requirement_text'))))][:30]
    excerpts = select_excerpts({'heading': f"{section['title']} {heading}", 'keywords': keywords,
                                'categories': ['technical']}, context['pool'], [], EXCERPT_BUDGET)
    view, fixed = _draft_view(segment)
    part = {'item': section.get('number') or '', 'section': section['title'], 'heading': heading,
            'tender_instructions': str((section.get('rft') or {}).get('instructions') or '')[:1500]}
    label = f"{section['title']} – {heading}" if heading != section['title'] else section['title']
    blocks, findings, removed, total, open_points, claims = [], [], 0, 0, [], []
    for index, batch in enumerate(batches(given)):
        lines = requirement_lines(batch, context)
        payload = {'part': part, 'requirements': lines, 'tender_excerpts': [{'text': item['text']} for item in excerpts],
                   'company': context['company'], 'tender': context['tender'], 'method': context['method']}
        if index == 0:
            payload['draft'] = view
        else:
            payload['earlier_text'] = ' '.join(str(b.get('text') or '') + ' ' + ' '.join(map(str, b.get('items') or []))
                                               for b in blocks if b.get('source') == 'ai')[:3000]
        instructions = INSTRUCTIONS.format(company=company, words=words_for(len(batch)),
                                           continuation=CONTINUATION if index else '')
        result = _call(payload, SCHEMA, instructions, context['stop'])
        if result.get('status') != 'completed' or not isinstance(result.get('proposal'), dict):
            return segment, [], 'provider_failed'
        data = result['proposal']
        tender_text = ' '.join([row['text'] for row in lines] + [item['text'] for item in excerpts])
        corpus = json.dumps({key: payload.get(key) for key in ('company', 'tender', 'method', 'draft', 'part',
                                                                'requirements')},
                            ensure_ascii=False).casefold() + ' ' + tender_text.casefold() + ' ' + company.casefold()
        written, cut, count = _clean(data.get('blocks'), fixed if index == 0 else {}, corpus, context['tender_shingles'])
        blocks += written
        removed, total = removed + cut, total + count
        open_points += data.get('open_points') or []
        claims += data.get('answers') or []
    prose = [b for b in blocks if b.get('source') == 'ai']
    if not prose or (total and removed / total > MAX_REMOVED_SHARE):
        return segment, [finding('INFO', 'AI_PART_REJECTED',
                                 f'{label}: the AI text failed the checks ({removed} of {total} sentences named '
                                 f'facts not in the tender or company data, or copied the tender); the no-AI '
                                 f'draft is kept.')], 'fallback'
    if removed:
        findings.append(finding('INFO', 'AI_SENTENCES_REMOVED',
                                f'{label}: {removed} AI sentence(s) were removed: they named facts not in the '
                                f'tender or company data, or copied the tender.'))
    done = _answered(blocks, claims, given, context.get('party') or ())
    missing = [row['id'] for row in given if row['id'] not in done]
    if missing:
        findings.append(finding('WARN', 'AI_ANSWER_MISSING',
                                f"{label}: {len(missing)} of {len(given)} requirement(s) given to the AI writer have "
                                f"no sentence that answers them with substance and show for review "
                                f"({', '.join(missing[:6])}{'…' if len(missing) > 6 else ''})."))
    findings += _open_points(label, open_points)
    head = [b for b in segment if b.get('type') == 'part']
    return head + blocks, findings, 'ai'


def context_for(requirements, pool, facts, cfg, analysis, stop):
    from .tailored_authoring import method_elements, method_for, tender_values

    values = tender_values(analysis, facts)
    method = method_for(analysis)
    tender_text = ' '.join(str(row.get('requirement_text') or '') for row in requirements) + ' ' + ' '.join(
        str(item.get('text') or '') for item in pool)
    return {'requirements': requirements, 'pool': pool, 'stop': stop,
            'company_name': (cfg.get('company') or {}).get('name') or 'Rejlers',
            'company': _company(cfg), 'tender': _tender(values), 'method': _method(method),
            'elements': method_elements(method, values), 'party': re.findall(r'[A-Za-z]+', str(values['client'])),
            'tender_shingles': shingles(tender_text)}


LETTER_SCHEMA = {'type': 'object', 'additionalProperties': False, 'required': ['text'], 'properties': {'text': _TEXT}}
LETTER_INSTRUCTIONS = """You write one paragraph of the covering letter of {company}'s technical proposal for a
tender. The letter's other paragraphs (thanks, company profile, offer validity) are written already.
Rules:
1. Say what this proposal sets out for this tender and how it meets the client's need, in two or three
   sentences and at most {words} words, first person plural ("we", "our").
2. Use only the facts in "tender", "proposal_items", "scope" and "draft". Never invent names, numbers, dates,
   durations, standards, projects, staff or claims about {company}; no praise.
3. Never copy tender sentences. Write only text the client reads: no notes, references or remarks."""
LETTER_WORDS = 70


def ai_letter_paragraph(context, draft, title, sections):
    """(text, status) for the covering letter's paragraph on this tender: the AI writer's, checked like
    every AI sentence (no invented fact, no copied tender text, within the length); otherwise the
    no-AI `draft` with status 'fallback' or 'provider_failed' (RADAI_PROPOSAL_RULES §11)."""
    company = context['company_name']
    scope = [str(row.get('requirement_text') or '')[:300] for row in context['requirements']
             if row.get('source_role') == 'scope' and row.get('candidate_outcome') == 'validated'][:8]
    items = [' '.join(str(s.get('title') or '').split()) for s in sections or []
             if not s.get('parent') and s.get('kind') not in ('cover', 'letter', 'toc', 'divider')][:40]
    payload = {'tender_title': title, 'tender': context['tender'], 'proposal_items': items, 'scope': scope,
               'draft': draft}
    result = _call(payload, LETTER_SCHEMA, LETTER_INSTRUCTIONS.format(company=company, words=LETTER_WORDS),
                   context['stop'])
    if result.get('status') != 'completed' or not isinstance(result.get('proposal'), dict):
        return draft, 'provider_failed'
    text = ' '.join(str(result['proposal'].get('text') or '').split())
    corpus = (json.dumps(payload, ensure_ascii=False) + ' ' + company).casefold()
    parts = sentences(text)
    if (not parts or len(_words(text)) > LETTER_WORDS * 1.3 or '[' in text
            or any(invented(s, corpus) or shingles(s) & context['tender_shingles'] for s in parts)):
        return draft, 'fallback'
    return text, 'ai'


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
