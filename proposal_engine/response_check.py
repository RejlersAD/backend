"""Does the proposal really respond to a tender requirement? (RADAI_PROPOSAL_RULES §14)

Three outcomes, judged on the substance of one response unit (a sentence, a bullet with its lead,
a table row, or an enclosed document's name):

- answered: the unit takes up what the requirement asks for (the terms of its obligation, every
  duty of a requirement that states several), its limits are compatible, and it says how the
  requirement is met: the approach, the responsible role, the output, the timing or the arrangement
  its type needs. A restatement of the requirement is not an answer.
- partial: the unit takes up the subject only in part, only restates it, or states other limits.
- needs_checking: nothing in the proposal takes up the requirement.

Answer IDs stored on blocks and claims made by an AI writer are never evidence on their own.

Framework independent: plain strings in, plain dictionaries out.
"""
import math
import re
from collections import Counter

ANSWERED, PARTIAL, NEEDS_CHECKING = 'answered', 'partial', 'needs_checking'

# Words that carry no subject: parties, modal and generic verbs, document words, fillers.
STOP = set('''
a about above accordance according after all also an and any applicable are as at be been before being below
between bid bidder bidders both but by can carry carried client company comply complied compliance conduct
contract contractor contractors could deliver delivered do document documents due during each ensure ensured
etc execute executed for from full fully furnish given has have herein hereof hereunder however if in include
included includes including into is it its itself make made may must necessary no not of on only or other
otherwise our out over owner per perform performed prepare prepared proposal proposals provide provided
provides providing purchaser regard related relevant rejlers required requirement requirements respect
respective section sections shall should so such suitable supply take taken tender tenderer tenderers than
that the their them then there these they this those through to under undertake undertaken unless upon us
use used where whether which while who will with within without would work works service services project
scope following follows mentioned specified stated listed indicated described accordance as-per item items
part parts per whole herewith hereby therein thereof thereto whereby submit submitted submission
submissions enclose enclosed attach attached issue issued
'''.split())
OBLIGATION = re.compile(r'\b(?:shall|must|should|is\s+(?:required|expected|requested)\s+to|are\s+(?:required|expected|'
                        r'requested)\s+to|is\s+to|are\s+to|will\s+be\s+required\s+to)\b', re.I)
NOT_A_RESPONSE = re.compile(r'^\s*(?:see\s+item|for\s+rejlers.{0,40}see\s+item|upload\s+(?:the|document)\b|\[insert\b)', re.I)
INSERT = re.compile(r'\[Insert[^\]]*\]|\{\{field:[^}]+\}\}')
MAX_TERMS = 8
WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-']+")


def stem(word):
    word = word.casefold()
    word = re.sub(r'(?:isations?|izations?|ations?|ments?|ings?|ions?|ers?|ed|es|s)$', '', word) if len(word) > 5 else word
    return word[:7]


def terms(requirement_text, extra_stop=()):
    """The requirement's subject terms, in order: the words of what it obliges (after "shall"),
    else of the whole text; party names and generic words left out."""
    text = ' '.join(str(requirement_text or '').split())
    stop = STOP | {w.casefold() for w in extra_stop}
    match = OBLIGATION.search(text)
    candidates = [text[match.end():]] if match else []
    candidates.append(text)
    for candidate in candidates:
        words = []
        for word in WORD.findall(candidate):
            if word.casefold() in stop or len(word) < 3 and not word.isupper() or word.isdigit() and len(word) < 3:
                continue
            key = stem(word)
            if key not in words:
                words.append(key)
        if len(words) >= 2 or candidate is candidates[-1]:
            return words[:MAX_TERMS]
    return []


ENCLOSED = 'Enclosed: '
MIN_TERMS = 2     # a requirement with one subject word cannot be shown answered by word matching
MIN_WORDS = 6      # a title or a label is not a response


def needed(count):
    """Terms a response must take up: both of two, else at least 60 % (and never fewer than 2)."""
    return count if count <= 2 else max(2, math.ceil(0.6 * count))


def unit_stems(text):
    return {stem(word) for word in WORD.findall(str(text or ''))}


def is_response(text):
    text = str(text or '').strip()
    if INSERT.search(text) or '☐' in text:
        return False
    if text.startswith(ENCLOSED):   # a document the section encloses answers a request for it
        return len(text.split()) > 2
    return len(text.split()) >= MIN_WORDS and not NOT_A_RESPONSE.match(str(text))


_NEGATIVE = re.compile(r"\b(?:not|never|without|prohibited|excluded|excludes|cannot|mustn't|no)\b", re.I)
_LIMIT = re.compile(r'\b(?:up to|at most|at least|maximum|minimum|no later than|within)\b', re.I)
_MEASURE = re.compile(r'\b(\d+(?:,\d{3})*(?:\.\d+)?)\s*((?:(?:working|calendar|business)\s+)?'
                      r'(?:hours?|days?|weeks?|months?|years?|copies|drawings?|units?|reports?|bar|mm|kv|kw))\b', re.I)
_FORMAT = re.compile(r'\b(?:pdf|dwg|dxf|tiff|xlsx|docx|native|editable|hard[- ]cop(?:y|ies))\b', re.I)


def _constraints(text):
    text = ' '.join(str(text).casefold().split())
    return (bool(_NEGATIVE.search(text)), set(_LIMIT.findall(text)),
            {(n.replace(',', ''), unit.rstrip('s')) for n, unit in _MEASURE.findall(text)}, set(_FORMAT.findall(text)))


def _compatible(required, actual):
    return required[0] == actual[0] and all(a <= b for a, b in zip(required[1:], actual[1:]))


def compatible_constraints(requirement_text, response_text):
    return _compatible(_constraints(requirement_text), _constraints(response_text))


def responds(requirement_text, response_text, extra_stop=()):
    """True when the response text takes up the requirement's own subject (not just shared words)."""
    wanted = terms(requirement_text, extra_stop)
    if len(wanted) < MIN_TERMS or not is_response(response_text):
        return False
    return (len(set(wanted) & unit_stems(response_text)) >= needed(len(wanted))
            and compatible_constraints(requirement_text, response_text))


# What an answer must add beyond the requirement's own words, by requirement type (method_match):
# how, who, output, when or the arrangement. Generic English, no tender words.
SUBSTANCE = {
    'activity': re.compile(r'\b(?:by|using|through|against|based\s+on|agree\w*|record\w*|check\w*|review\w*|verif\w*|'
                           r'workshops?|method\w*|approach|steps?|outputs?|registers?|inputs?|responsible|lead|'
                           r'before|after|each|every)\b', re.I),
    'deliverable': re.compile(r'\b(?:outputs?|check\w*|review\w*|approv\w*|verif\w*|formats?|native|pdf|revision|'
                              r'transmittals?|registers?|records?|before|after|each|every)\b', re.I),
    'reporting': re.compile(r'\b(?:daily|weekly|monthly|quarterly|each|every|kick-?off|meetings?|minutes|agenda|'
                            r'covers?|progress|look-ahead|actions?|start|end|close-?out)\b', re.I),
    'personnel': re.compile(r'\b(?:manager|lead|leader|engineers?|specialists?|designers?|coordinator|responsible|'
                            r'qualified|qualifications?|experience|assigned|nominated|cvs?|team)\b', re.I),
    'hse': re.compile(r'\b(?:permits?|site\s+rules|induction|ppe|escort|risk\s+assessments?|briefings?|toolbox|'
                      r'plan|procedures?|training|supervis\w*|arrangements?)\b', re.I),
    'quality': re.compile(r'\b(?:check\w*|review\w*|verif\w*|approv\w*|audit\w*|records?|checklists?|plan|'
                          r'independent|lead|engineers?|before|signed)\b', re.I),
    'document_control': re.compile(r'\b(?:numbered|numbering|revision|registers?|transmittals?|edms|procedure|'
                                   r'controlled|index|formats?|native|pdf|issu\w*|each|every|review\w*)\b', re.I),
}
NEW_WORDS = 2   # an answer adds at least this many subject words of its own


def has_substance(requirement_text, response_text, kind=None, extra_stop=()):
    """True when the response says how the requirement is met, not only what it asks for."""
    text = str(response_text or '')
    if text.startswith(ENCLOSED):
        return True   # the enclosed document is the answer to a request for it
    if kind is None:
        from .method_match import requirement_type
        kind = requirement_type(requirement_text)
    pattern = SUBSTANCE.get(kind)
    if pattern is None:
        return True   # a schedule or administrative rule: a clear commitment is the whole answer
    own = unit_stems(requirement_text)
    stop = STOP | {w.casefold() for w in extra_stop}
    added = {stem(w) for w in WORD.findall(text) if w.casefold() not in stop and len(w) > 2} - own
    if len(added) < NEW_WORDS:
        return False
    return any(stem(match.group(0).split()[0]) not in own for match in pattern.finditer(text))


_DUTY_SPLIT = re.compile(r';\s+|\.\s+(?=[A-Z])|,?\s+and\s+(?=(?:shall|must|will|to)\b)|:\s+(?=\S)')


def duties(requirement_text, extra_stop=()):
    """[terms] of each duty a requirement states, when it states more than one (each needs an answer)."""
    parts = [part for part in _DUTY_SPLIT.split(' '.join(str(requirement_text or '').split())) if part.strip()]
    if len(parts) < 2:
        return []
    out = [found for part in parts if len(found := terms(part, extra_stop)) >= MIN_TERMS]
    return out if len(out) > 1 else []


def assess(requirement_text, response_text, extra_stop=(), kind=None):
    """ANSWERED, PARTIAL or None for one response unit (see the module docstring)."""
    wanted = terms(requirement_text, extra_stop)
    if len(wanted) < MIN_TERMS or not is_response(response_text):
        return None
    have = unit_stems(response_text)
    hits = len(set(wanted) & have)
    if hits < max(2, math.ceil(needed(len(wanted)) / 2)):
        return None
    if hits < needed(len(wanted)) or not compatible_constraints(requirement_text, response_text):
        return PARTIAL
    if any(len(set(part) & have) < needed(len(part)) for part in duties(requirement_text, extra_stop)):
        return PARTIAL   # a requirement with several duties: every one must be taken up
    return ANSWERED if has_substance(requirement_text, response_text, kind, extra_stop) else PARTIAL


def sentences(text):
    return [part.strip() for part in re.split(r'(?<=[.;:!?])\s+(?=[A-Z(\[])', str(text or '')) if part.strip()]


def block_units(blocks):
    """The response units of written blocks: sentences, each bullet with its lead, each table row
    with its column names. Headings and part titles are never a response."""
    units = []
    for block in blocks or []:
        kind = block.get('type')
        if (kind in ('heading', 'part', 'figure', 'page_break', 'upload', 'placeholder')
                or block.get('internal_only') or block.get('source') == 'client_form'):
            continue
        if kind == 'bullets':
            lead = str(block.get('text') or '')
            units += [f'{lead} {item}' for item in block.get('items') or []]
            continue
        if kind == 'table':
            columns = ' '.join(str(c) for c in block.get('columns') or block.get('header') or [])
            units += [f"{columns}: {' '.join(str(cell) for cell in row)}" for row in block.get('rows') or []]
            continue
        units += sentences(block.get('text'))
    return [unit for unit in units if is_response(unit)]


def check_responses(requirements, section_units, extra_stop=()):
    """{requirement id: {'status', 'sections', 'response'}} for every requirement.

    `requirements`: [{'id', 'requirement_text'}]; `section_units`: {section key: [unit text]}
    (sentences of the written text plus the names of documents the section encloses).
    """
    index, units = {}, []
    for key, texts in section_units.items():
        for text in texts:
            if not is_response(text):
                continue
            number = len(units)
            units.append((key, text, _constraints(text)))
            for word in unit_stems(text):
                index.setdefault(word, set()).add(number)
    out = {}
    for row in requirements:
        text = row.get('requirement_text') or row.get('text')
        wanted = terms(text, extra_stop)
        hits = Counter(n for word in set(wanted) for n in index.get(word, ()))
        need = needed(len(wanted))
        candidates = sorted((n for n, count in hits.items() if len(wanted) >= MIN_TERMS and count >= need),
                            key=lambda n: (-hits[n], n))
        required = _constraints(text)
        found = [n for n in candidates if _compatible(required, units[n][2])]
        kind = row.get('response_type')
        verdicts = {n: assess(text, units[n][1], extra_stop, kind) for n in found}
        answered = [n for n in found if verdicts[n] == ANSWERED]
        nearest = sorted((n for n, count in hits.items() if len(wanted) >= MIN_TERMS
                          and count >= max(2, math.ceil(need / 2))), key=lambda n: (-hits[n], n))[:20]
        if not answered and duties(text, extra_stop):
            # Several duties: each may be answered in its own sentence of the same section.
            answered = _answered_across(text, list(dict.fromkeys(found + nearest)), units, extra_stop, kind)
        partial = [n for n in found if n not in answered] if not answered else []
        if not answered and not partial:
            # Part of the subject taken up somewhere: worth a person's look, never an answer.
            # A unit whose limits conflict ("DWG" for "PDF", "will not") is not a partial answer: it
            # goes to the constraint review.
            partial = [n for n in nearest if _compatible(required, units[n][2])
                       and assess(text, units[n][1], extra_stop, kind) == PARTIAL][:3]
        chosen = answered or partial
        sections = list(dict.fromkeys(units[n][0] for n in chosen))
        out[row['id']] = {'status': ANSWERED if answered else PARTIAL if partial else NEEDS_CHECKING,
                          'sections': sections, 'response': units[chosen[0]][1][:300] if chosen else '',
                          'terms': wanted, 'constraint_review': bool(candidates and not found)}
    return out


def _answered_across(text, found, units, extra_stop, kind):
    """The units of one section that together answer every duty of a requirement stating several."""
    parts = duties(text, extra_stop)
    for section in dict.fromkeys(units[n][0] for n in found):
        mine = [n for n, unit in enumerate(units) if unit[0] == section and is_response(unit[1])]
        chosen = []
        for part in parts:
            unit = next((n for n in mine if len(set(part) & unit_stems(units[n][1])) >= needed(len(part))
                         and has_substance(text, units[n][1], kind, extra_stop)), None)
            if unit is None:
                break
            chosen.append(unit)
        else:
            return list(dict.fromkeys(chosen))
    return []
