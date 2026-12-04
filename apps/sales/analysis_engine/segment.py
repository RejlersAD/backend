"""Phase 2: document roles, clause segmentation and clause categories.

Everything here is tender-neutral: roles come from the workspace folder, generic file-name
and heading vocabulary, and the opportunity's own reference (a runtime value, never a
constant). Every decision carries a rule id so a report can show why it was made.
"""
from dataclasses import asdict, dataclass, field
import re

# ---------------------------------------------------------------- document roles

ROLES = ('own_document', 'correspondence', 'instructions', 'scope', 'terms', 'commercial_form',
         'questionnaire', 'drawing', 'tender_document', 'internal', 'other')

_FOLDER_ROLES = {'proposal': 'own_document', 'submitted': 'own_document', 'internal': 'internal',
                 'award': 'other'}
_NAME_ROLES = (
    ('role.name.instructions', 'instructions',
     r'\b(?:itb|itt|ifb|rfp|rft|instructions?\s+to\s+(?:bidders?|tenderers?)|invitation\s+to\s+(?:bid|tender))\b'),
    ('role.name.scope', 'scope', r'\b(?:sow|scope\s+of\s+(?:work|services?)|terms\s+of\s+reference|tor|specifications?)\b'),
    ('role.name.terms', 'terms',
     r'\b(?:t\s*&\s*c|terms\s+and\s+conditions|general\s+conditions|special\s+conditions|gcc|scc|contract\s+(?:form|agreement|draft))\b'),
    ('role.name.commercial', 'commercial_form', r'\b(?:boq|bill\s+of\s+quantit\w+|price\s+schedule|pricing|rates?\s+schedule|commercial)\b'),
    ('role.name.questionnaire', 'questionnaire', r'\b(?:questionnaire|pre-?qualification|eoi\s+form|vendor\s+registration)\b'),
    ('role.name.drawing', 'drawing', r'\b(?:drawings?|dwg|p\s*&\s*id|layout|isometric)\b'),
)
_DRAWING_SUFFIXES = {'.dwg', '.dgn', '.dxf'}


def document_role(name, folder='', own_reference='', has_messages=False):
    """(role, rule_id) for one source. `own_reference` is the opportunity's own code."""
    lowered = str(name or '').lower()
    stem = re.sub(r'[_\-.]+', ' ', lowered)
    if own_reference and own_reference.lower() in lowered:
        return 'own_document', 'role.own_reference_in_name'
    if folder in _FOLDER_ROLES:
        return _FOLDER_ROLES[folder], f'role.folder.{folder}'
    if any(lowered.endswith(suffix) for suffix in _DRAWING_SUFFIXES):
        return 'drawing', 'role.drawing_format'
    if has_messages or lowered.endswith(('.msg', '.eml')):
        return 'correspondence', 'role.email'
    for rule_id, role, pattern in _NAME_ROLES:
        if re.search(pattern, stem):
            return role, rule_id
    if folder == 'correspondence':
        return 'correspondence', 'role.folder.correspondence'
    if folder == 'tender':
        return 'tender_document', 'role.folder.tender'
    return 'other', 'role.default'


# ---------------------------------------------------------------- clause segmentation

@dataclass
class Clause:
    number: str
    heading: str
    text: str
    location: str
    level: int
    rule_id: str
    parent: str = ''
    categories: list = field(default_factory=list)
    start: int = 0   # character span of the clause in its text piece
    end: int = 0

    def as_dict(self):
        return asdict(self)


_NUMBER = r'(?:\d{1,2}(?:\.\d{1,3}){0,4})'
# "12.1 Text", "12.1. Text", "Clause 12.1 Text", "Article 5 - Text"
_LEADING = re.compile(rf'^\s*(?:(?:clause|article|section|part)\s+)?({_NUMBER})\.?\s*[-–:)]?\s+(\S.*)$', re.I)
# "Text 12.1" (number printed after the text: right-to-left layouts, some PDF exports)
_TRAILING = re.compile(rf'^\s*(\S.{{2,}}?)\s+({_NUMBER})\s*\.?$')
# "(a) Text", "a) Text", "(iv) Text"
_LETTERED = re.compile(r'^\s*\(?([a-z]|[ivx]{1,4})\)\s+(\S.*)$')
_MAX_HEADING = 120
# "0.5 %", "2.5 km", "1.5 days": a measured quantity at the start of a line, not a clause number
_QUANTITY = re.compile(r'^\d+[.,]\d+\s*(?:%|(?:mm|cm|km|m|kg|t|tons?|kw|mw|hrs?|hours?|days?|weeks?|months?|years?)\b)', re.I)


def _level(number):
    return number.count('.') + 1


def _plausible(number):
    """Reject numbers that read as quantities or years rather than clause numbers."""
    head = number.split('.')[0]
    return len(head) <= 2 and int(head) > 0


def split_clauses(location, text):
    """Clauses of one text piece; text before the first number is kept as a preamble."""
    clauses, current, numbered = [], None, None
    preamble, preamble_end, position = [], 0, 0
    for line in str(text or '').split('\n'):
        start, position = position, position + len(line) + 1
        stripped = line.strip()
        if not stripped:
            continue
        match, rule_id = _LEADING.match(stripped), 'clause.leading_number'
        number = heading = ''
        if match and _plausible(match.group(1)) and not _QUANTITY.match(stripped):
            number, heading = match.group(1), match.group(2)
        else:
            trailing = _TRAILING.match(stripped)
            if trailing and '.' in trailing.group(2) and _plausible(trailing.group(2)) \
                    and not re.search(r'(?:\d|%|\$)\s*$', trailing.group(1)):
                number, heading, rule_id = trailing.group(2), trailing.group(1), 'clause.trailing_number'
        if number:
            current = Clause(number=number, heading=heading[:_MAX_HEADING], text=heading, location=location,
                             level=_level(number), rule_id=rule_id,
                             parent=number.rsplit('.', 1)[0] if '.' in number else '', start=start, end=start + len(line))
            clauses.append(current)
            numbered = current
            continue
        lettered = _LETTERED.match(stripped)
        if lettered and numbered is not None:
            label = f'{numbered.number}({lettered.group(1)})'
            current = Clause(number=label, heading=lettered.group(2)[:_MAX_HEADING], text=lettered.group(2),
                             location=location, level=numbered.level + 1, rule_id='clause.lettered_item',
                             parent=numbered.number, start=start, end=start + len(line))
            clauses.append(current)
            continue
        if current is None:
            preamble.append(stripped)
            preamble_end = start + len(line)
        else:
            current.text = f'{current.text}\n{stripped}'
            current.end = start + len(line)
    if preamble:
        clauses.insert(0, Clause(number='', heading=preamble[0][:_MAX_HEADING], text='\n'.join(preamble),
                                 location=location, level=0, rule_id='clause.preamble', end=preamble_end))
    return clauses


# ---------------------------------------------------------------- clause categories

# (category, rule id, pattern). Generic contract and tender vocabulary only.
CATEGORY_RULES = (
    ('liability', 'category.liability', r'\b(?:limitation\s+of\s+liability|liabilit(?:y|ies)\s+(?:cap|shall\s+not\s+exceed)|consequential\s+(?:loss|damages?)|indemnif\w+)\b'),
    ('liquidated_damages', 'category.liquidated_damages', r'\b(?:liquidated\s+damages|delay\s+damages|penalt(?:y|ies)\s+for\s+delay|\bld\s*s?\b)'),
    ('payment', 'category.payment', r'\b(?:payment\s+terms?|invoic\w+|days\s+(?:from|after)\s+(?:receipt|invoice)|retention|advance\s+payment)\b'),
    ('bonds_guarantees', 'category.bonds', r'\b(?:performance\s+(?:bond|guarantee|security)|bid\s+(?:bond|security)|bank\s+guarantee)\b'),
    ('insurance', 'category.insurance', r'\binsurance\b|\binsured\b'),
    ('warranty', 'category.warranty', r'\b(?:warrant(?:y|ies)|defects?\s+liability|guarantee\s+period)\b'),
    ('termination', 'category.termination', r'\b(?:terminat\w+|suspension|suspend)\b'),
    ('confidentiality_ip', 'category.confidentiality_ip', r'\b(?:confidential\w*|intellectual\s+property|copyright|non-?disclosure)\b'),
    ('hse', 'category.hse', r'\b(?:health,?\s+safety|hse|hseq|environment(?:al)?\s+management|permit\s+to\s+work)\b'),
    ('law_disputes', 'category.law_disputes', r'\b(?:governing\s+law|arbitration|dispute\s+resolution|jurisdiction)\b'),
    ('tax', 'category.tax', r'\b(?:vat|value\s+added\s+tax|withholding\s+tax|taxes)\b'),
    ('submission', 'category.submission', r'\b(?:submission|submit(?:ted)?|closing\s+date|bid\s+due|deadline|technical\s+(?:offer|proposal)|commercial\s+(?:offer|proposal))\b'),
    ('evaluation', 'category.evaluation', r'\b(?:evaluation\s+criteria|weight(?:ing)?|scor(?:e|ing)|technical\s+evaluation|pass(?:/|\s+or\s+)fail)\b'),
    ('schedule', 'category.schedule', r'\b(?:completion\s+date|programme|schedule|milestone|duration|commencement)\b'),
    ('personnel', 'category.personnel', r'\b(?:key\s+personnel|cvs?|curriculum\s+vitae|manpower|qualifications?\s+of\s+(?:staff|personnel))\b'),
    ('scope', 'category.scope', r'\b(?:scope\s+of\s+(?:work|services?)|the\s+(?:contractor|consultant)\s+shall|deliverables?)\b'),
)
_COMPILED = tuple((category, rule_id, re.compile(pattern, re.I)) for category, rule_id, pattern in CATEGORY_RULES)


def classify_clause(text, heading=''):
    """[{category, rule_id, matched}] ordered by strength: heading matches first, then text."""
    found = []
    for category, rule_id, pattern in _COMPILED:
        in_heading = pattern.search(heading or '')
        in_text = pattern.search(text or '')
        if in_heading or in_text:
            found.append({'category': category, 'rule_id': rule_id,
                          'matched': (in_heading or in_text).group(0)[:60], 'in_heading': bool(in_heading)})
    found.sort(key=lambda item: not item['in_heading'])
    return found


def segment(location, text):
    """Clauses with their categories, ready to store as JSON (text as a span of the piece, not a copy)."""
    rows = []
    for clause in split_clauses(location, text):
        clause.categories = classify_clause(clause.text, clause.heading)
        row = clause.as_dict()
        row.pop('text')
        row.pop('location')  # the chunk holds it
        rows.append(row)
    return rows
