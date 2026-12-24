"""Which method library element applies to a tender requirement (RADAI_PROPOSAL_RULES §5, §7, §11).

Applicability, not keyword similarity. An element is attached to a requirement only when:

- it is a kind of element that answers the requirement's type (a reporting duty is answered by a
  meeting or report arrangement, a personnel duty by a role, a work activity by a work step, ...);
- its action agrees with the requirement's action where both state one (verify <-> check,
  prepare <-> engineering step, submit <-> issue step);
- it shares the requirement's subject nouns, not only generic words;
- it is clearly the best candidate: a weak score or a tie between two elements attaches nothing.

The method passed in is already the tender's own: the methods of its confirmed work types over the
general method (tailored_authoring.method_for). What the element says is filled with this tender's
values by the caller. Nothing here names a client, a tender or a discipline.

Framework independent: plain strings and dictionaries in and out.
"""
import json
import math
import re
from functools import lru_cache
from pathlib import Path

from .response_check import STOP, WORD, stem

# --- requirement types and what answers each (the "what, how, who, output, checks" frame) -------

ACTIVITY, DELIVERABLE, REPORTING, PERSONNEL, HSE, QUALITY, DOCUMENTS, SCHEDULE, ADMIN = (
    'activity', 'deliverable', 'reporting', 'personnel', 'hse', 'quality', 'document_control', 'schedule', 'admin')

# The order matters: the first type whose pattern matches is the requirement's type.
TYPE_PATTERNS = (
    (HSE, re.compile(r'\b(?:ppe|personal\s+protective|protective\s+(?:equipment|clothing)|permits?[- ]to[- ]work|'
                     r'work\s+permits?|medical\s+(?:examination|fitness|check)|first\s+aid|site\s+(?:rules|safety|access|induction)|'
                     r'safety\s+(?:rules|regulations|induction|training|shoes|boots|helmets?|equipment)|'
                     r'hse\s+(?:rules|regulations|procedures|requirements|plan|induction|training)|induction|'
                     r'emergency\s+(?:response|procedures?))\b', re.I)),
    (PERSONNEL, re.compile(r'\b(?:personnel|staff|candidates?|cvs?|curriculum\s+vitae|r[eé]sum[eé]s?|manpower|'
                           r'qualifications?|years?\s+of\s+experience|team\s+members?|key\s+persons?|replacement|'
                           r'mobili[sz]\w*|demobili[sz]\w*|interviews?|proficien\w*|designers?\s+shall|engineers?\s+shall|'
                           r'nominat\w*|(?:project|study|technical|lead)\s+(?:manager|lead|leader|engineer)|'
                           r'single\s+point\s+of\s+contact)\b', re.I)),
    (REPORTING, re.compile(r'\b(?:(?:daily|weekly|monthly|quarterly|progress|status)\s+reports?|reports?\s+(?:shall|must)\s+cover|'
                           r'meetings?|minutes|kick[- ]?off|presentations?|notify|notification|inform|'
                           r'correspondence|look[- ]ahead)\b', re.I)),
    (DOCUMENTS, re.compile(r'\b(?:transmittals?|document\s+(?:control|numbering|register|management)|file\s+names?|'
                           r'folders?|native\s+(?:files?|format)|editable|electronic\s+cop(?:y|ies)|hard[- ]cop(?:y|ies)|'
                           r'formats?|pdf|dwg|dxf|revision\s+(?:blocks?|index|numbers?|clouds?|indicators?)|title\s+blocks?|'
                           r'edms|submittals?|in\s+english)\b', re.I)),
    (SCHEDULE, re.compile(r'\b(?:schedule|programme|completion\s+date|slippage|delays?|milestones?|on\s+time|'
                          r'within\s+(?:\d+|[a-z]+)\s+(?:working\s+|calendar\s+)?(?:days?|weeks?|months?)|'
                          r'\d+\)?\s+(?:[a-z]+\s+)?(?:working|calendar|business)\s+(?:days?|weeks?))\b', re.I)),
    (QUALITY, re.compile(r'\b(?:quality|qa/?qc|qa|qc|audits?|checklists?|inspection\s+and\s+test\s+plan|'
                         r'(?:shall|must)\s+be\s+(?:checked|verified|validated|approved|reviewed)|'
                         r'(?:check|verify|validate)\s+(?:each|every|all)|accuracy|correctness)\b', re.I)),
    (DELIVERABLE, re.compile(r'\b(?:submit|issue|deliver|hand\s*over|furnish|transfer)\w*\b.{0,80}'
                             r'\b(?:reports?|drawings?|documents?|deliverables?|calculations?|studies|study|models?|'
                             r'registers?|lists?|plans?|data\s*sheets?|specifications?|files?)\b|\bdeliverables?\b', re.I)),
)

# Action classes: the kind of work a verb names. Stems are matched at the start of a word.
VERB_CLASSES = {
    'gather': ('collect', 'gather', 'obtain', 'request', 'search', 'survey', 'visit', 'measur', 'investigat', 'identif',
               'walkdown', 'site verif', 'inventor', 'compil'),
    'produce': ('design', 'develop', 'prepar', 'draft', 'model', 'calculat', 'analy', 'assess', 'evaluat', 'stud',
                'updat', 'convert', 'produc', 'creat', 'estimat',
                'simulat', 'defin', 'establish', 'recommend', 'writ', 'revis', 'incorporat', 'digiti', 'redraw',
                'build', 'determin', 'specif', 'select', 'size', 'facilitat'),
    'verify': ('check', 'verif', 'validat', 'review', 'approv', 'audit', 'test', 'inspect', 'confirm', 'reconcil',
               'sign', 'endors', 'screen'),
    'issue': ('submit', 'issu', 'deliver', 'transfer', 'hand over', 'handover', 'upload', 'transmit', 'furnish',
              'send', 'distribut', 'archiv'),
    'coordinate': ('report', 'meeting', 'attend', 'present', 'notif', 'inform', 'coordinat', 'communicat', 'liais',
                   'plan', 'schedul', 'monitor', 'control', 'track', 'manag', 'kick', 'close', 'chair', 'organis',
                   'organiz', 'lead'),
    'staff': ('assign', 'deploy', 'mobili', 'demobili', 'replac', 'train', 'recruit', 'interview', 'nominat',
              'employ', 'staff', 'shortlist'),
    'protect': ('compl', 'follow', 'observ', 'wear', 'abid', 'adher', 'safeguard', 'protect'),
}
# Verbs that only say work is done ("perform a survey"); they count only when nothing else names the work.
LIGHT_VERBS = ('perform', 'carry out', 'carried out', 'conduct', 'execut', 'implement', 'undertak')

_VERB_STEMS = sorted(((stem_, name) for name, stems in VERB_CLASSES.items() for stem_ in stems),
                     key=lambda item: -len(item[0]))

# Stages of technical work (the order in which a work step is normally done).
STAGES = (
    ('Inputs and planning', re.compile(r'\b(?:surveys?|collect|gather|review.*(?:data|information)|inspect|verify|'
                                       r'site verification|identify|register of|inputs?|basis|kick[- ]?off|data request)\b', re.I)),
    ('Engineering and preparation', re.compile(r'\b(?:design|develop|prepare|draft|model|calculate|analyse|analyze|'
                                                r'update|convert|draw|study|assess|perform|repeat|workshops?)\b', re.I)),
    ('Checks and assurance', re.compile(r'\b(?:check|review(?:ed)?|approve|validate|audits?|quality|test)\b', re.I)),
    ('Issue and close-out', re.compile(r'\b(?:submit|issue|deliver|transfer|hand ?over|upload|close[- ]?out|final)\b', re.I)),
)

# Words that never decide applicability: parties, generic engineering and document words.
GENERIC = set('''
rejlers client company contractor consultant bidder tenderer engineer engineering contract tender services service
work works scope project projects activities activity requirement requirements required relevant applicable all each
every any other necessary appropriate full complete completed including include includes given agreed approved
current existing new final per based approval approvals following stated listed specified respective various details detail
information time times period phase stage stages part parts general overall develop developed update updated
maintain maintained undertake support assist establish implement achieve apply cover covers meet follow identify
identified ensure related relating regarding needed need needs used using make made
'''.split())

# The element kinds that answer each requirement type, in order of preference. An empty tuple: a
# short commitment is the full answer (nothing is forced in).
FRAME = {
    ACTIVITY: ('step', 'service', 'discipline'),
    DELIVERABLE: ('step', 'check', 'document_control'),
    REPORTING: ('communication',),
    PERSONNEL: ('role',),
    HSE: ('hse',),
    QUALITY: ('check', 'qa', 'review'),
    DOCUMENTS: ('document_control',),
    SCHEDULE: (),
    ADMIN: (),
}
# Kinds whose fit is decided by the type gate and the subject nouns; the rest also need agreeing actions.
GATED = {'communication', 'role', 'hse', 'document_control', 'check', 'qa', 'review'}
# Shared subject words are weighted by how specific they are among the method's elements (a word few
# elements use says more than one most of them use). The minimum weight an element needs to apply:
MIN_WEIGHT = {'step': 2.5, 'service': 2.5, 'discipline': 2.5}
MIN_GATED_WEIGHT = 1.5
# Kinds named by what they govern: their fit follows the requirement's main subject (see topic()).
TOPIC_KINDS = {'document_control', 'communication', 'hse'}
STAGE_BONUS = 0.5
MIN_SCORE_GAP = 0.5   # the best element must beat the next one by this much, else nothing is attached


def requirement_type(text):
    """The type of a requirement: what kind of answer it needs."""
    value = ' '.join(str(text or '').split())
    for kind, pattern in TYPE_PATTERNS:
        if kind == REPORTING and pattern.search(value) and not pattern.search(main_action(value)):
            continue   # a meeting or report named only on the side ("... site visit after the kick-off meeting")
        if pattern.search(value):
            return kind
    return ACTIVITY if actions(value) - {'protect'} else ADMIN


# Where a duty's main action ends: a clause, a time phrase or a relative clause.
_MAIN_END = re.compile(r'[,;:.(]|\b(?:after|before|following|during|prior\s+to|upon|once|when|until|and\s+thus|'
                       r'and\s+then|which|that|where|so\s+that|in\s+order\s+to)\b', re.I)


def main_action(text):
    """The words that say what a duty is: the subject before its obligation word and the action after
    it, up to the first clause or time phrase ("Contractor shall conduct a site visit after the kick-off
    meeting": "Contractor shall conduct a site visit")."""
    value = ' '.join(str(text or '').split())
    found = _MODAL.search(value)
    before, after = (value[:found.start()], value[found.end():]) if found else ('', value)
    subject = re.split(r'[,;:]', before)[-1].split()[-8:]
    action = _MAIN_END.split(after, maxsplit=1)[0].split()[:8]
    return ' '.join(subject + action)


def stage_of(text):
    """The stage of technical work a text belongs to: the stage of its first matching word."""
    found = [(match.start(), index) for index, (_, pattern) in enumerate(STAGES) if (match := pattern.search(text or ''))]
    return STAGES[min(found)[1]][0] if found else 'Engineering and preparation'


# The endings a verb stem may take ("prepar-e", "prepar-ation", "model-l-ing"); anything else is
# another word that only starts the same way ("attend-ees").
_VERB_ENDING = re.compile(r'(?:e|es|ed|d|s|ing|ion|ions|ation|ations|y|ies|ied|ise|ize|ises|izes|ised|ized|ising|'
                          r'izing|se|ze|sed|zed|sing|zing|sis|ses|ance|ances|ence|ment|ments|ate|ates|ated|ating|'
                          r'ted|ting|ned|ning|led|ling|t|ts|ement|ements|ure|ures)?')


def _verb_word(word, stem_):
    if not word.startswith(stem_):
        return False
    rest = word[len(stem_):]
    if rest[:1] and rest[:1] == stem_[-1:]:
        rest = rest[1:]   # a doubled consonant: "plan-n-ed", "model-l-ing"
    return bool(_VERB_ENDING.fullmatch(rest))


def actions(text):
    """The action classes a text names."""
    value = ' '.join(str(text or '').casefold().split())
    words = re.findall(r'[a-z]+', value)
    found = set()
    for stem_, name in _VERB_STEMS:
        if name in found:
            continue
        if ' ' in stem_:
            if re.search(r'(?<![a-z])' + re.escape(stem_), value):
                found.add(name)
        elif any(_verb_word(word, stem_) for word in words):
            found.add(name)
    if not found and any(re.search(r'(?<![a-z])' + verb, value) for verb in LIGHT_VERBS):
        found.add('produce')   # "perform the work": the object names the kind of work, when there is one
    return found


def action_words(text):
    """The stems of the words of a text that are forms of an action verb."""
    single = [stem_ for stem_, _ in _VERB_STEMS if ' ' not in stem_]
    return {stem(low.replace('-', '')) for low in (word.casefold() for word in WORD.findall(str(text or '')))
            if any(_verb_word(low, stem_) for stem_ in single)}


def nouns(text, extra_stop=()):
    """The subject words of a text (stems): not parties, stop words or generic words. Words that are
    also verbs ("report", "model") stay: they name the subject; agreeing actions are checked apart."""
    stop = STOP | GENERIC | {w.casefold() for w in extra_stop}
    out = set()
    for word in WORD.findall(str(text or '')):
        low = word.casefold()
        if low in stop or len(low) < 3 or low.isdigit():
            continue
        if low.endswith('ed') and any(_verb_word(low, stem_) for stem_, _ in _VERB_STEMS if ' ' not in stem_):
            continue   # "verified", "reviewed": the action, already compared as an action, not a subject
        out.add(stem(low.replace('-', '')))   # "mark-up" and "markups" are one word
    return out


# --- the method's elements -------------------------------------------------------------------------

def _row(value, size):
    cells = list(value) if isinstance(value, (list, tuple)) else [value]
    return [str(cell) for cell in cells[:size]] + [''] * max(0, size - len(cells))


def elements(method, fill=lambda text: text):
    """[element]: every applicable piece of the method as {'kind', 'id', 'fields', 'text', 'stage'}."""
    out = []

    def add(kind, index, fields):
        fields = {key: fill(value) for key, value in fields.items() if value}
        text = ' '.join(fields.values())
        out.append({'kind': kind, 'id': f'{kind}:{index}', 'fields': fields, 'text': text, 'nouns': nouns(text),
                    'actions': actions(text),
                    'stage': stage_of(' '.join([fields.get('name', ''), fields.get('how', '')]) or text)})

    for i, value in enumerate(method.get('steps') or []):
        name, how, output = _row(value, 3)
        add('step', i, {'name': name, 'how': how, 'output': output})
    for i, value in enumerate(method.get('scope_of_services') or []):
        name, how = _row(value, 2)
        add('service', i, {'name': name, 'how': how})
    for i, value in enumerate(method.get('disciplines') or []):
        name, how = _row(value, 2)
        add('discipline', i, {'name': name, 'how': how})
    for i, value in enumerate(method.get('roles') or []):
        name, duty = _row(value, 2)
        add('role', i, {'name': name, 'duty': duty})
    for key in ('checks', 'qa', 'review_process', 'document_control'):
        kind = {'checks': 'check', 'review_process': 'review'}.get(key, key)
        for i, value in enumerate(method.get(key) or []):
            add(kind, i, {'how': _row(value, 1)[0]})
    for i, value in enumerate(method.get('communication') or []):
        name, when, content = _row(value, 3)
        add('communication', i, {'name': name, 'when': when, 'content': content})
    for i, value in enumerate(method.get('hse') or []):
        name, how = _row(value, 2)
        add('hse', i, {'name': name, 'how': how})
    return out


# --- matching -------------------------------------------------------------------------------------

def weights(method_elements):
    """{subject word: weight}: ln(1 + elements / elements using the word)."""
    count = {}
    for element in method_elements:
        for word in element.get('nouns') or nouns(element['text']):
            count[word] = count.get(word, 0) + 1
    total = max(1, len(method_elements))
    return {word: math.log(1 + total / used) for word, used in count.items()}


_MODAL = re.compile(r'\b(?:shall|must|will|(?:is|are)\s+required\s+to|(?:is|are)\s+to)\b', re.I)


def topic(text, extra_stop=()):
    """The subject words of what a requirement is about: the subject of a passive duty ("A separate
    transmittal shall be prepared ..."), else the object right after the duty's verb ("... shall
    prepare the inspection plan for ...", "Conduct site surveys")."""
    value = ' '.join(str(text or '').split())
    found = _MODAL.search(value)
    if found and nouns(value[:found.start()], extra_stop):
        return nouns(' '.join(value[:found.start()].split()[-6:]), extra_stop)
    rest = value[found.end():] if found else value
    rest = re.split(r'[,;:.]', rest, maxsplit=1)[0].split()
    if rest[:1] and rest[0].casefold() == 'be':
        rest = rest[1:]
    return nouns(' '.join(rest[1:7]), extra_stop)


def _score(requirement, kind, element, extra_stop):
    """A score for one element, or None when it does not apply."""
    if element['kind'] != kind:
        return None
    offered = (element.get('nouns') or nouns(element['text'])) - requirement['party']
    shared = requirement['nouns'] & offered
    # A word that is the requirement's own action ("review", "check") is compared as an action too:
    # as a subject it counts half.
    weight = sum(requirement['weights'].get(word, 0.0) * (0.5 if word in requirement['verbs'] else 1.0)
                 for word in shared)
    mine, theirs = requirement['actions'], element.get('actions') or actions(element['text'])
    if mine and theirs and not (mine & theirs) and not (kind in TOPIC_KINDS and shared & requirement.get('topic', set())):
        # Different kinds of work: never attached on shared words alone. A rule of a gated kind
        # (document control, reporting, HSE ...) that takes up the requirement's main subject applies
        # whatever verb the requirement uses ("a transmittal shall be prepared").
        return None
    if kind not in GATED:
        if not mine and not theirs:
            return None
        if requirement['stage'] == element['stage']:
            weight += STAGE_BONUS
        return weight if shared and weight >= MIN_WEIGHT.get(kind, MIN_GATED_WEIGHT) else None
    # A rule or role is attached on two shared subject words, or on the requirement's main subject;
    # one incidental shared word ("period", "site") is not enough.
    if len(shared) < 2 and not shared & requirement.get('topic', set()):
        return None
    return weight if shared and weight >= MIN_GATED_WEIGHT else None


def match(text, method_elements, extra_stop=(), kind=None):
    """{'type', 'stage', 'elements': {kind: element}} for one requirement. An element is attached
    only when it applies (see the module docstring); kinds with no clear best element are absent."""
    rtype = kind or requirement_type(text)
    requirement = {'nouns': nouns(text, extra_stop), 'actions': actions(text), 'stage': stage_of(text),
                   'party': {stem(w.casefold()) for w in extra_stop}, 'weights': weights(method_elements),
                   'verbs': action_words(text), 'topic': topic(text, extra_stop)}
    scored = {wanted: _best(requirement, wanted, method_elements, extra_stop) for wanted in FRAME.get(rtype, ())}
    scored = {wanted: pair for wanted, pair in scored.items() if pair}
    best = {wanted: element for wanted, (_, element) in scored.items()}
    found = {}
    if rtype == ACTIVITY:
        # How (one work element) and, where one applies, the check of its result.
        work = next((best[wanted] for wanted in ('step', 'service', 'discipline') if wanted in best), None)
        if work:
            found[work['kind']] = work
            check = match_kind(requirement, 'check', method_elements, extra_stop)
            if check:
                found['check'] = check
    elif rtype == DELIVERABLE:
        # The output (the work step that produces it) and its check; else the document control rule.
        found = {wanted: best[wanted] for wanted in ('step', 'check') if wanted in best}
        if not found and 'document_control' in best:
            found['document_control'] = best['document_control']
    else:
        # The kind whose best element fits the requirement most closely (the frame's order breaks ties).
        order = FRAME.get(rtype, ())
        top = min(scored, key=lambda wanted: (-scored[wanted][0], order.index(wanted)), default=None)
        if top:
            found[top] = best[top]
    return {'type': rtype, 'stage': requirement['stage'], 'elements': found}


def _best(requirement, kind, method_elements, extra_stop=()):
    """(score, element) of the clearly best element of one kind, or None."""
    scored = sorted(((score, element['id'], element) for element in method_elements
                     if (score := _score(requirement, kind, element, extra_stop)) is not None),
                    key=lambda item: (-item[0], item[1]))
    # A rule named by what it governs (a document, a meeting, a site rule) that takes up the requirement's
    # main subject comes before one that shares only side words ("a transmittal ... listing every drawing number": the transmittal rule, not numbering).
    if kind in TOPIC_KINDS:
        on_topic = [item for item in scored if requirement['topic'] & (item[2].get('nouns') or nouns(item[2]['text']))]
        scored = on_topic or scored
    if not scored or (len(scored) > 1 and scored[0][0] - scored[1][0] < MIN_SCORE_GAP):
        return None
    return scored[0][0], scored[0][2]


def match_kind(requirement, kind, method_elements, extra_stop=()):
    found = _best(requirement, kind, method_elements, extra_stop)
    return found[1] if found else None


# --- tender duties as Rejlers actions --------------------------------------------------------------

LEGAL_FORMS = {'LLC', 'PJSC', 'QPSC', 'PLC', 'LTD', 'INC', 'WLL', 'FZE', 'FZCO', 'SAOG', 'BSC', 'QSC', 'SPC'}


def client_names(client):
    """The names a tender uses for its client: the full name, the short name in brackets
    ("... Company (XYZCO)") and a capitalised short name inside it ("XYZCO Refinery")."""
    client = ' '.join(str(client or '').split())
    if not client:
        return []
    names = [client, *re.findall(r'\(([A-Za-z][\w&.-]{1,14})\)', client),
             *[word for word in re.findall(r'\b[A-Z][A-Z0-9&]{2,9}\b', client) if word not in LEGAL_FORMS]]
    return list(dict.fromkeys(name for name in names if name))


_PASSIVE = re.compile(r'^(?P<subject>.+?)\s+(?:shall|must|will|is\s+to|are\s+to)\s+(?P<neg>not\s+)?be\s+(?P<rest>\S.+)$', re.I)
_ACTIVE = re.compile(r'^(?P<subject>.+?)\s+(?:shall|must)\s+(?P<neg>not\s+)?(?P<verb>[a-z]+)\s+(?P<rest>\S.*)$', re.I)
_CONDITION = re.compile(r'\b(?:if|unless|whether|optional(?:ly)?|may|might|on\s+request|upon\s+request|if\s+requested|'
                        r'as\s+requested|where\s+requested|at\s+(?:the\s+)?(?:client|company|owner)[’\']?s?\s+(?:discretion|option))\b',
                        re.I)
_SINGULAR_LEAD = re.compile(r'^(?:each|every|any|the\s+\w+\s+of)\b', re.I)


def _plural(subject):
    """True when a noun phrase is plural (agreement of "is/are", "covers/cover")."""
    # The head noun phrase: up to a preposition or a participle ("drawings issued at revision C").
    phrase = re.sub(r'^(?:the|a|an)\s+(?:following\s+)?', '', re.sub(r'^.*,\s+', '', subject.strip()), flags=re.I)
    head = re.split(r'\s+(?:of|for|in|on|to|with|from|under|by|at)\s+|\s+(?=\w+(?:ed|ing)\b)', phrase, maxsplit=1)[0].split()
    if not head or _SINGULAR_LEAD.match(subject):
        return False
    if re.match(r'^(?:all|both|these|those|several|many)\b', subject, re.I) or 'and' in (w.casefold() for w in head):
        return True   # "documents and drawings" are plural
    last = re.sub(r'\W', '', head[-1]).casefold()
    if last in COLLECTIVE or last in _PLURAL_PRONOUNS:
        return True
    return last.endswith('s') and not last.endswith(('ss', 'us', 'is', 'sis'))


# Nouns that take a plural verb in a tender's duties ("selected staff report for duty").
COLLECTIVE = {'staff', 'personnel', 'people', 'crew', 'workforce'}


def _third_person(verb):
    low = verb.casefold()
    if re.search(r'(?:s|sh|ch|x|z|o)$', low):
        return verb + 'es'
    if re.search(r'[^aeiou]y$', low):
        return verb[:-1] + 'ies'
    return {'have': 'has', 'be': 'is'}.get(low, verb + 's')


def _and_be(rest, verb):
    """"... and be removed" after a rewritten verb: "... and are removed"."""
    return re.sub(r'\b(and|or)\s+be\b', rf'\1 {verb}', rest)


def _lower_first(text):
    # An acronym or a word with capitals inside it ("HSE", "MoM", "eDMS") keeps its case.
    return text if re.match(r'^(?:[A-Z]{2,}\b|\w+[A-Z])', text) else text[:1].lower() + text[1:]


# --- the tender's wording, tidied without changing what it says ------------------------------------

def _strings(value):
    if isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _strings(item)
    elif isinstance(value, str):
        yield value


@lru_cache(maxsize=1)
def _vocabulary():
    """(ordinary words, acronyms): the words the company's method texts write in lower case, and the
    ones they write in capitals. A tender word in capitals is an ordinary word written as a defined term
    ("SERVICES") only when the methods use it as an ordinary word and never as an acronym."""
    plain, capitals = set(STOP) | GENERIC | COLLECTIVE, set()
    for path in (Path(__file__).parent / 'methods').glob('*.json'):
        try:
            data = json.loads(path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        for text in _strings(data):
            for word in re.findall(r'[A-Za-z]+', text):
                (capitals if word.isupper() and len(word) > 1 else plain).add(word if word.isupper() else word.casefold())
    return frozenset(plain), frozenset(capitals)


# Words after which a subject needs no article.
_NO_ARTICLE = set('''
the a an all each every any some no its their his her our your this that these those such both either neither
several many few much more most other another one two three four five six seven eight nine ten in on at by for
with where when if upon after before during within prior as per under from to and or it they we he she you there
here only also further where whereas once until unless'''.split())
_PLURAL_PRONOUNS = {'they', 'we', 'you', 'these', 'those', 'both'}
_FREQUENCY = r'(?:daily|weekly|fortnightly|bi-weekly|monthly|quarterly|yearly|annual)'


def _defined_terms(text, client, company):
    """Defined terms in the proposal's words: the parties by name (the rule work items already use),
    other ordinary words written in capitals as a normal defined term ("SERVICES" → "Services";
    "Rejlers PERSONNEL" → "Rejlers personnel"). Acronyms and names stay as written."""
    from .scope_reader import _proposal_terms

    text = re.sub(r'\b(?:COMPANY|OWNER|EMPLOYER|CLIENT|PURCHASER)\b', client, text) if client else text
    text = _proposal_terms(text, company)
    plain, capitals = _vocabulary()
    names = {word for name in [company, *client_names(client)] for word in re.findall(r'[A-Za-z]+', name)}
    words = re.findall(r'[A-Za-z]+', text)
    if len(words) >= 4 and sum(word.isupper() for word in words) * 2 > len(words):
        return text   # a heading or a line in capitals: kept as it is

    def case(found):
        word = found.group(0)
        if len(word) < 4 or word in names or word in capitals or word.casefold() not in plain:
            return word
        before = re.search(r'([A-Za-z]+)\W*$', text[:found.start()])
        return word.lower() if before and before.group(1) in names else word.capitalize()

    return re.sub(r'\b[A-Z]{4,}\b', case, text)


def _phrasing(text):
    """Common slips in a tender's phrasing, corrected without changing its meaning."""
    text = re.sub(rf'\b({_FREQUENCY})\s+(?!basis\b)({_FREQUENCY})\b', r'\1/\2', text, flags=re.I)   # "weekly monthly"
    text = re.sub(rf'\bon\s+({_FREQUENCY}(?:/{_FREQUENCY})?)\s+basis\b', r'on a \1 basis', text, flags=re.I)
    text = re.sub(r'\bkick[\s-]*of+\s+meeting', 'kick-off meeting', text, flags=re.I)
    return text


def _without_label(value):
    """A duty that starts with its own heading ("Reporting outline: The report shall ...", "HSE plan:
    This shall cover ..."): the heading goes, or names the subject that "this" / "it" stands for."""
    found = re.match(r'^([A-Za-z][\w&/ -]{1,40}?):\s+(?=\S)', value)
    if not found or len(found.group(1).split()) > 5 or _MODAL.search(found.group(1)):
        return value
    rest = value[found.end():]
    pronoun = re.match(r'(?:This|It)\s+(?=\w)', rest)
    if pronoun:
        label = found.group(1)
        return f"The {label if re.match(r'^[A-Z]{2,}', label) else _lower_first(label)} {rest[pronoun.end():]}"
    return rest if _MODAL.search(rest) else value


def _subject(subject, client, company):
    """The subject of a duty rewritten as "Ensure that <subject> ...": defined terms written out, the
    tender's article kept, and one added to a bare singular noun ("project status report")."""
    raw = subject.strip()
    had_the = bool(re.match(r'^the\s+', raw, re.I))
    raw = re.sub(r'^the\s+', '', raw, flags=re.I)
    subject = _defined_terms(raw, client, company)
    first = subject.split()[0] if subject.split() else ''
    names = {company, *client_names(client)}
    if not first or any(subject.startswith(name) for name in names if name):
        return subject
    defined = bool(re.match(r'^[A-Z]{4,}\b', raw)) and first.istitle()   # "SERVICES" → "the Services"
    body = subject if defined else _lower_first(subject)
    if had_the or defined or first.casefold() == 'following':
        return f'the {body}'
    low = first.casefold()
    if (',' not in body and body[:1].islower() and re.fullmatch(r'[a-z][a-z-]*', low)
            and low not in _NO_ARTICLE and not _plural(body)):
        return f'the {body}'   # a bare singular noun: "project status report"
    return body


def _tidy(text, client, company):
    return _phrasing(_defined_terms(text, client, company))


def tidy_wording(text, client, company='Rejlers'):
    """A Rejlers action taken from the tender (a scope work item) in the proposal's words: defined
    terms written out and common slips corrected, without changing what it says."""
    return _tidy(text, client, company) if text else text


def duty_action(text, client, company='Rejlers'):
    """A tender duty as the action Rejlers takes ("Verify X against Y", "Ensure that each report covers
    ..."), or '' when it is not one: a client duty, a negation, a condition, an option or a notice."""
    from .scope_reader import as_commitment

    value = ' '.join(str(text or '').split()).rstrip(' .;:')
    parts = []
    for part in re.split(r'(?<=[.;])\s+(?=[A-Z])', value):
        # A sentence is its own duty only with its own obligation or condition; a list item
        # ("... submit: Inspection and test plan. Document register") stays with what it lists.
        if parts and not re.search(r'\b(?:shall|must|will|may|might|should|is\s+required|are\s+required)\b', part, re.I):
            parts[-1] = f'{parts[-1]} {part}'
        else:
            parts.append(part)
    if len(parts) > 1:
        # Each sentence on its own: a conditional or optional sentence stays with a person, the
        # mandatory ones are still Rejlers' actions (validation shows the requirement partly answered).
        actions_ = [found for part in parts if (found := duty_action(part, client, company))]
        return '; '.join(actions_[:1] + [_lower_first(found) for found in actions_[1:]])
    if not value or _CONDITION.search(value):
        return ''
    parties = [re.escape(name) for name in client_names(client)] + ['company', 'client', 'employer', 'owner', 'purchaser']
    if re.search(rf"(?:^|[,;:]\s+)(?:the\s+)?(?:{'|'.join(parties)})(?:[’']s)?\s+(?:shall|will|must|may|is\s+responsible)\b",
                 value, re.I):
        return ''
    value = _without_label(value)
    # "Awarded CONTRACTOR", "Successful BIDDER": the qualifier is part of the defined party.
    value = re.sub(r'\b(?:awarded|successful|selected|appointed)\s+(?=(?:the\s+)?(?:CONTRACTOR|CONSULTANT|BIDDER|TENDERER)\b)',
                   '', value, flags=re.I)
    committed = as_commitment(value, client, company)
    if committed and not re.search(r'\b(?:shall|must)\b', committed, re.I):
        return _tidy(committed, client, company)
    passive = _PASSIVE.match(value)
    if passive:
        if passive['neg']:
            return ''
        subject = _subject(passive['subject'], client, company)
        verb = 'are' if _plural(subject) else 'is'
        return f"Ensure that {subject} {verb} {_tidy(_and_be(passive['rest'], verb), client, company)}"
    active = _ACTIVE.match(value)
    if active and not active['neg']:
        if re.search(r'\b(?:contractor|consultant|bidder|tenderer|vendor|supplier)\b', active['subject'], re.I):
            return ''   # a party phrase as_commitment did not resolve: left for a person
        subject = _subject(active['subject'], client, company)
        plural = _plural(subject)
        verb = active['verb'] if plural else _third_person(active['verb'])
        rest = _and_be(active['rest'], 'are' if plural else 'is')
        return f"Ensure that {subject} {verb} {_tidy(rest, client, company)}"
    return ''


# --- what an element contributes to the answer ------------------------------------------------------

def substance(element):
    """The sentence(s) an attached element adds: how, who, output, when or the arrangement."""
    fields, kind = element['fields'], element['kind']

    def sentence(text):
        text = ' '.join(str(text or '').split()).strip()
        if not text:
            return ''
        text = text[:1].upper() + text[1:]
        return text if text[-1] in '.!?' else text + '.'

    if kind == 'step':
        out = sentence(fields.get('how'))
        return f"{out} Output: {sentence(fields['output'])}" if fields.get('output') else out
    if kind in ('service', 'discipline', 'hse'):
        return sentence(fields.get('how'))
    if kind == 'role':
        duty = fields.get('duty') or ''
        return sentence(f"Responsible: {fields.get('name')}" + (f" ({_lower_first(duty.rstrip('.'))})" if duty else ''))
    if kind == 'communication':
        when = fields.get('when') or ''
        content = fields.get('content') or ''
        return sentence(f"{fields.get('name')}" + (f" ({_lower_first(when)})" if when else '')
                        + (f": {_lower_first(content)}" if content else ''))
    return sentence(fields.get('how'))
