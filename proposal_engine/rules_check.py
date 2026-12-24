"""RADAI_PROPOSAL_RULES.md section 14: the checks every version passes before it is shown.

Framework-independent: input is the stored version content, its configuration, the delivered PDF
and the reference texts (the approved sample and old proposals, for the originality check only).
The result goes on the review screen only and is always labelled "For Review", never
"submission-ready". Client forms and company documents are exempt from the originality check.
"""
from __future__ import annotations

import json
import re
from collections import defaultdict

LABEL = 'For Review'
AREAS = ('layout', 'content', 'facts', 'language', 'originality')
# Filler: words that say nothing a reviewer could check.
FILLER = re.compile(
    r"\b(?:world[- ]class|state[- ]of[- ]the[- ]art|cutting[- ]edge|best[- ]in[- ]class|second\s+to\s+none|"
    r"seamless(?:ly)?|synerg(?:y|ies|istic)|leverag(?:e|es|ing)|holistic|unparall?eled|unmatched|one[- ]stop|"
    r"go[- ]to|game[- ]chang\w*|in\s+today'?s\s+(?:fast|competitive)\w*|it\s+goes\s+without\s+saying)\b", re.I)
# Work-type words that belong only to tenders whose own text uses them (wrong scope).
SCOPE_TERMS = ('pre-FEED', 'FEED', 'HAZOP', 'HAZID', 'EPC', 'as-built', 'PMC', 'detailed engineering',
               'feasibility study', 'commissioning', 'HYSYS')
FORM_HANDLERS = {'tender_forms', 'client_form'}
FORM_MODES = {'qualification'}   # the company's own form (fixed declaration wording and tables)
SHINGLE = 8


def _words(text):
    return re.findall(r'[a-z0-9]+', str(text or '').casefold())


def block_texts(block):
    """The printable strings of a stored block (paragraph, heading, list, table)."""
    out = [block.get('text')] if block.get('text') else []
    out += [item for item in block.get('items') or [] if isinstance(item, str)]
    for row in ([block.get('columns')] if block.get('columns') else []) + list(block.get('rows') or []):
        out += [cell for cell in row if isinstance(cell, str)]
    return [str(text) for text in out if str(text).strip()]


def drafted_paragraphs(content, config):
    """(section label, text) of every drafted text: not the cover, client forms, company forms or
    company documents."""
    by_key = {section['key']: section for section in config.get('sections') or []}
    out = []
    for section in content.get('sections') or []:
        spec = by_key.get(section['key']) or {}
        parts = spec.get('parts') or []
        company_form = bool(parts) and all(part.get('mode') in FORM_MODES for part in parts)
        if section.get('kind') in ('cover', 'evidence', 'toc', 'divider') or spec.get('handler') in FORM_HANDLERS \
                or company_form:
            continue
        title, number = str(section.get('title') or ''), str(spec.get('number') or '')
        label = title if not number or title.startswith(number) else f'{number} {title}'
        for block in section.get('blocks') or []:
            if block.get('type') == 'upload':
                continue
            out += [(label, text) for text in block_texts(block) if not text.lstrip().startswith('[')]
    return out


def _check(passed, detail, items=()):
    return {'pass': bool(passed), 'detail': detail, 'items': list(items)[:50]}


def layout_check(pdf_path, page_map, template_fonts, margins_pt=None):
    """Measured on every generated page: one page size (a page may be turned for a wide table), only the template's fonts (symbol glyphs
    fall back per character as in Word), and body text inside the side margins."""
    import pymupdf

    from .convert import _font_key, _is_text

    wanted = {_font_key(name) for name in template_fonts}
    editable = {item['page'] for item in page_map or [] if item.get('editable')}
    problems, sizes = [], set()
    with pymupdf.open(str(pdf_path)) as pdf:
        for number in sorted(editable) or range(1, pdf.page_count + 1):
            page = pdf[number - 1]
            sizes.add(tuple(sorted((round(page.rect.width), round(page.rect.height)))))
            for block in page.get_text('rawdict')['blocks']:
                for line in block.get('lines', []):
                    for span in line['spans']:
                        key = _font_key(span['font'])
                        if wanted and not any(key.startswith(w) or w.startswith(key) for w in wanted) and any(
                                _is_text(char['c']) for char in span['chars']):
                            problems.append(f"page {number}: text in {span['font']}")
                if margins_pt and block.get('lines') and block.get('type') == 0:
                    left, right = margins_pt
                    x0, _, x1, _ = block['bbox']
                    if x0 < left - 6 or x1 > page.rect.width - right + 6:
                        problems.append(f'page {number}: text outside the side margins')
    if len(sizes) > 1:
        problems.append(f'{len(sizes)} page sizes: {sorted(sizes)}')
    problems = list(dict.fromkeys(problems))
    return _check(not problems, f'{len(editable) or "all"} generated pages measured' +
                  (f'; {len(problems)} problem(s)' if problems else ''), problems)


def rendered_check(measured, pdf_path, docx_path, content):
    """The layout check with the defects seen in the delivered Word file and PDF (render_check)."""
    from .render_check import check

    found = check(pdf_path, docx_path, content.get('sections') or [])
    items = [*measured['items'], *found]
    return _check(measured['pass'] and not found, measured['detail'] + (
        f'; {len(found)} formatting defect(s) in the Word file and PDF' if found else
        '; Word file and PDF checked for cut-off text, broken tables, stray headings and blank pages'), items)


def content_check(content):
    """Every requirement is answered (linked to a section), flagged (listed open on the review
    screen) or confirmed not applicable by a person."""
    requirements = content.get('requirement_matrix') or []
    linked = {rid for section in content.get('sections') or [] for rid in section.get('requirement_ids') or []}
    matrix = {row.get('requirement_id'): row for row in content.get('compliance_matrix') or []}
    answered = flagged = not_applicable = 0
    unaccounted = []
    for requirement in requirements:
        rid = requirement['id']
        row = matrix.get(rid) or {}
        status = str(row.get('compliance_status') or row.get('reviewer_disposition') or '').casefold()
        if 'not applicable' in status and row.get('reviewed_by'):
            not_applicable += 1
        elif rid in linked:
            answered += 1
        elif row:   # shown on the review screen's requirement matrix as open
            flagged += 1
        else:
            unaccounted.append(f"{rid}: {str(requirement.get('requirement_text') or '')[:120]}")
    detail = (f'{len(requirements)} requirements: {answered} answered, {flagged} flagged for people, '
              f'{not_applicable} confirmed not applicable' + (f', {len(unaccounted)} unaccounted' if unaccounted else ''))
    scope = scope_coverage(content)
    if scope['total']:
        detail += (f"; mandatory contractor scope: {scope['answered']} addressed, {scope['partial']} partly, "
                   f"{scope['needs_checking']} unanswered of {scope['total']}")
    return _check(not unaccounted, detail, unaccounted)


def scope_coverage(content):
    """{'total', 'answered', 'partial', 'needs_checking'} of the tender's mandatory scope duties of the
    contractor (not the client's), by the substance of their responses."""
    matrix = {row.get('requirement_id'): row for row in content.get('compliance_matrix') or []}
    counts = {'total': 0, 'answered': 0, 'partial': 0, 'needs_checking': 0}
    for requirement in content.get('requirement_matrix') or []:
        row = matrix.get(requirement['id']) or {}
        if (requirement.get('source_role') != 'scope' or requirement.get('applicability') != 'mandatory'
                or requirement.get('candidate_outcome', 'validated') != 'validated'
                or requirement.get('client_responsibility') or row.get('review_group') == 'Client responsibilities'):
            continue
        counts['total'] += 1
        status = row.get('response_status')
        counts[status if status in ('answered', 'partial') else 'needs_checking'] += 1
    return counts


def facts_check(content, findings):
    """Every fact has a source on the review screen; proposed methods are marked for approval."""
    facts = (content.get('build_meta') or {}).get('facts') or {}
    missing = [key for key, value in facts.items() if isinstance(value, dict) and value.get('value')
               and not value.get('source')]
    codes = {f.get('code') for f in findings}
    uses_method = bool((content.get('build_meta') or {}).get('tailored'))
    unmarked = uses_method and 'METHOD_NOT_APPROVED' not in codes and 'METHOD_APPROVED' not in codes
    items = [f'{key}: no source' for key in missing] + (['proposed method not marked for approval'] if unmarked else [])
    return _check(not items, f'{len(facts)} facts with sources' + (f'; {len(items)} problem(s)' if items else ''), items)


GENERIC_MIN_WORDS = 12
_STEM_WORD = re.compile(r'[a-z][a-z\-]{3,}')


def _stems(text):
    from .response_check import STOP, stem

    return {stem(word.replace('-', '')) for word in _STEM_WORD.findall(str(text or '').casefold()) if word not in STOP}


def generic_sentences(paragraphs, tender_text, method_text, client=''):
    """[(label, sentence)]: drafted sentences that would fit any tender (§5): no number, not the client's
    name, and no word of this tender that the company's generic method wording does not also use."""
    specific = _stems(tender_text) - _stems(method_text)
    names = [name for name in re.findall(r'[A-Za-z][\w&-]{2,}', str(client or '')) if len(name) > 2]
    out = []
    for label, text in paragraphs:
        for sentence in re.split(r'(?<=[.!?])\s+', text):
            if len(_words(sentence)) < GENERIC_MIN_WORDS or re.search(r'\d', sentence):
                continue
            if any(re.search(rf'(?<!\w){re.escape(name)}(?!\w)', sentence, re.I) for name in names):
                continue
            if not (_stems(sentence) & specific):
                out.append((label, sentence))
    return out


def language_check(paragraphs, tender_text, other_clients=None, method_text='', client=''):
    """No repetition, filler, other client's name or wrong-scope words in drafted text. Sentences that
    would fit any tender are listed for rewriting (review only: they do not fail the check, since the
    approved company method is generic by design until a tender's values fill it)."""
    items = []
    seen = defaultdict(set)
    for label, text in paragraphs:
        for sentence in re.split(r'(?<=[.!?])\s+', text):
            words = _words(sentence)
            if len(words) >= 12:
                seen[' '.join(words)].add(label)
        if match := FILLER.search(text):
            items.append(f'{label}: filler "{match.group(0)}"')
        if other_clients is not None and (match := other_clients.search(text)):
            items.append(f'{label}: another client named ("{match.group(0)}")')
    for sentence, labels in seen.items():
        if len(labels) > 1:
            items.append(f"repeated in {len(labels)} sections: \"{sentence[:90]}…\" ({'; '.join(sorted(labels)[:3])})")
    drafted = '\n'.join(text for _, text in paragraphs)
    for term in out_of_scope(drafted, tender_text):
        where = next(label for label, text in paragraphs if _term(term).search(text))
        items.append(f'{where}: "{term}" is not in this tender\'s scope')
    items = list(dict.fromkeys(items))
    detail = f'{len(paragraphs)} drafted texts read' + (f'; {len(items)} problem(s)' if items else '')
    generic = generic_sentences(paragraphs, tender_text, method_text, client) if method_text else []
    shown = list(items)
    if generic:
        detail += f'; {len(generic)} sentence(s) would fit any tender (make them specific)'
        shown += [f'{label}: would fit any tender: "{sentence[:90]}…"' for label, sentence in generic[:10]]
    result = _check(not items, detail, shown)
    result['generic_sentences'] = len(generic)
    return result


def _term(term):
    return re.compile(r'(?<![\w-])' + re.escape(term) + r'(?![\w-])', re.I)


def out_of_scope(text, tender_text):
    """The work-type words in `text` that the tender's own text never uses (wrong scope)."""
    return [term for term in SCOPE_TERMS if _term(term).search(str(text or ''))
            and not _term(term).search(str(tender_text or ''))]


def _shingles(words):
    return {' '.join(words[i:i + SHINGLE]) for i in range(len(words) - SHINGLE + 1)}


def originality_check(paragraphs, references, threshold=0.5, tender_text=''):
    """Drafted text that closely matches the approved sample or an old proposal is listed for
    rewriting. `references`: [(name, text)]. Wording the tender itself gives (its title, its
    requirements) is a fact of this tender, not copied text."""
    tender = _shingles(_words(tender_text))
    index = {}
    for name, text in references:
        for shingle in _shingles(_words(text)) - tender:
            index.setdefault(shingle, name)
    items = []
    for label, text in paragraphs:
        words = _words(text)
        if len(words) < 16:
            continue
        mine = _shingles(words)   # the share is of the whole text; the tender's own wording never counts
        hits = [index[s] for s in mine if s in index]
        if mine and len(hits) / len(mine) >= threshold:
            source = max(set(hits), key=hits.count)
            items.append(f'{label}: {len(hits) * 100 // len(mine)}% matches {source}: "{text[:80]}…"')
    return _check(not items, f'{len(paragraphs)} drafted texts compared with {len(references)} reference(s)' +
                  (f'; {len(items)} to rewrite' if items else ''), items)


def run(content, config, pdf_path, *, docx_path=None, page_map=None, template_fonts=(), margins_pt=None, references=(),
        tender_text='', other_clients=None, findings=(), method_text='', client=''):
    paragraphs = drafted_paragraphs(content, config)
    checks = {
        'layout': rendered_check(layout_check(pdf_path, page_map, template_fonts, margins_pt), pdf_path, docx_path,
                                 content),
        'content': content_check(content),
        'facts': facts_check(content, findings),
        'language': language_check(paragraphs, tender_text, other_clients, method_text, client),
        'originality': originality_check(paragraphs, references, tender_text=tender_text),
    }
    return {'label': LABEL, 'passed': all(check['pass'] for check in checks.values()), 'checks': checks}


def findings_of(result):
    """Review-screen findings of a result: one line per area (failures as WARN, never blocking a draft)."""
    out = [('INFO', 'RULES_CHECK', f"Rules check (RADAI_PROPOSAL_RULES §14): "
                                   f"{'passed' if result['passed'] else 'not passed'}; marked \"{result['label']}\".")]
    for area, check in result['checks'].items():
        out.append(('INFO' if check['pass'] else 'WARN', f'RULES_{area.upper()}',
                    f"{area.capitalize()}: {'pass' if check['pass'] else 'fail'} - {check['detail']}" +
                    (f" ({'; '.join(check['items'][:5])})" if check['items'] else '')))
    return out


def summary_json(result):
    return json.loads(json.dumps(result, default=str))
