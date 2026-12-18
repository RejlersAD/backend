"""Does the proposal really respond to a tender requirement? (RADAI_PROPOSAL_RULES §14)

A requirement is answered only by a sentence (a bullet with its lead, a table row, or an enclosed
document's name) that takes up what the requirement asks for: the terms of its obligation, not a
few words it shares with a heading. Everything else needs checking by a person.

Framework independent: plain strings in, plain dictionaries out.
"""
import math
import re
from collections import Counter

ANSWERED, NEEDS_CHECKING = 'answered', 'needs_checking'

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
        sections = list(dict.fromkeys(units[n][0] for n in found))
        out[row['id']] = {'status': ANSWERED if sections else NEEDS_CHECKING, 'sections': sections,
                          'response': units[found[0]][1][:300] if found else '', 'terms': wanted,
                          'constraint_review': bool(candidates and not found)}
    return out
