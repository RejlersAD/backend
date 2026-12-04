"""Phase 5: requirements found in the tender, matched against the capability profile.

The scorecard never guesses. A dimension gets a score only when every input it needs is
known: requirements come from tender text (with a source reference and rule id) and
capabilities come from the confirmed profile. Anything "unknown" is listed as an input Sales
must confirm, and the weighted total stays empty until every dimension and the approved
thresholds are known.
"""
import re

# Discipline vocabulary (generic engineering terms) -> profile discipline key.
DISCIPLINE_RULES = (
    ('process', r'\bprocess\s+(?:engineering|design|simulation|safety)\b|\bheat\s+and\s+material\s+balance\b'),
    ('mechanical_static', r'\b(?:static\s+equipment|pressure\s+vessels?|heat\s+exchangers?|storage\s+tanks?)\b'),
    ('mechanical_rotating', r'\b(?:rotating\s+equipment|pumps?\s+and\s+compressors?|compressors?|turbines?)\b'),
    ('piping', r'\b(?:piping|pipelines?|stress\s+analysis)\b'),
    ('civil_structural', r'\b(?:civil|structural|foundations?|steel\s+structures?)\b'),
    ('electrical', r'\b(?:electrical|power\s+distribution|switchgear|cathodic\s+protection)\b'),
    ('instrumentation_control', r'\b(?:instrumentation|control\s+systems?|dcs|scada|plc|i\s*&\s*c)\b'),
    ('telecom', r'\b(?:telecom(?:munications?)?|cctv|fibre\s+optic|fiber\s+optic)\b'),
    ('hse', r'\b(?:hazop|hazid|sil\s+(?:study|assessment)|qra|risk\s+assessment|fire\s+and\s+gas|hse\s+studies)\b'),
    ('asset_integrity', r'\b(?:asset\s+integrity|inspection|integrity\s+management|corrosion|rbi|risk[-\s]based\s+inspection)\b'),
    ('project_management', r'\b(?:project\s+management|project\s+controls?|planning\s+and\s+scheduling|cost\s+control)\b'),
    ('procurement_support', r'\b(?:procurement\s+support|vendor\s+(?:document|data)\s+review|technical\s+bid\s+evaluation)\b'),
    ('construction_supervision', r'\b(?:construction\s+supervision|site\s+supervision|construction\s+management)\b'),
    ('commissioning', r'\b(?:commissioning|pre-?commissioning|start-?up)\b'),
    ('digital', r'\b(?:digital\s+twin|data\s+management|3d\s+model(?:ling)?|bim|laser\s+scan(?:ning)?)\b'),
)
CERTIFICATION_RULES = (
    ('iso_9001', r'\biso\s*9001\b'),
    ('iso_14001', r'\biso\s*14001\b'),
    ('iso_45001', r'\biso\s*45001\b|\bohsas\s*18001\b'),
    ('iso_27001', r'\biso\s*(?:/iec\s*)?27001\b'),
    ('in_country_value', r'\b(?:in-?country\s+value|icv)\b'),
    ('trade_licence', r'\btrade\s+licen[cs]e\b'),
)
_DISCIPLINES = tuple((key, f'requirement.discipline.{key}', re.compile(pattern, re.I)) for key, pattern in DISCIPLINE_RULES)
_CERTIFICATIONS = tuple((key, f'requirement.certification.{key}', re.compile(pattern, re.I))
                        for key, pattern in CERTIFICATION_RULES)
CAPABILITY_SCORE = {'yes': 1.0, 'partner': 0.5, 'no': 0.0}
# Roles whose text states what the client asks for.
REQUIREMENT_ROLES = {'instructions', 'scope', 'terms', 'commercial_form', 'questionnaire', 'tender_document',
                     'correspondence'}


EXCERPT_CHARS = 120  # text kept on each side of a match


def find_requirements(text):
    """[{kind, key, rule_id, start, end, excerpt}] for disciplines and certifications named in the text
    (first mention of each in this text)."""
    text = text or ''
    found = []
    for kind, rules in (('discipline', _DISCIPLINES), ('certification', _CERTIFICATIONS)):
        for key, rule_id, pattern in rules:
            match = pattern.search(text)
            if match:
                excerpt = ' '.join(text[max(0, match.start() - EXCERPT_CHARS):match.end() + EXCERPT_CHARS].split())
                found.append({'kind': kind, 'key': key, 'rule_id': rule_id, 'start': match.start(),
                              'end': match.end(), 'excerpt': excerpt})
    return found


def _dimension(key, title, weight, rows, missing, rule_id):
    known = [row for row in rows if row['value'] in CAPABILITY_SCORE]
    complete = rows and len(known) == len(rows) and not missing
    score = round(100 * sum(CAPABILITY_SCORE[row['value']] for row in known) / len(known)) if complete else None
    return {'key': key, 'title': title, 'weight': weight, 'score': score, 'rule_id': rule_id,
            'status': 'scored' if score is not None else ('no_requirements_found' if not rows else 'inputs_unknown'),
            'workings': rows, 'missing_inputs': missing}


def build_scorecard(requirements, profile, weights, thresholds=None):
    """Engine scorecard with workings. `requirements`: {(kind, key): [source refs]}; `profile`: YAML dict."""
    disciplines = {row['key']: row for row in profile.get('disciplines', [])}
    certifications = {row['key']: row for row in profile.get('certifications', [])}
    rows = {'discipline': [], 'certification': []}
    missing = {'discipline': [], 'certification': []}
    for (kind, key), sources in sorted(requirements.items()):
        entry = (disciplines if kind == 'discipline' else certifications).get(key, {})
        value = entry.get('capability' if kind == 'discipline' else 'held', 'unknown')
        rows[kind].append({'requirement': key, 'name': entry.get('name', key), 'value': value,
                           'value_source': 'capability_profile', 'sources': sources[:5], 'sources_total': len(sources)})
        if value not in CAPABILITY_SCORE:
            missing[kind].append(f'Confirm {"capability" if kind == "discipline" else "whether we hold"}: '
                                 f'{entry.get("name", key)}')
    dimensions = [
        _dimension('engineering_capability', 'Engineering capability match', weights.get('engineering_capability'),
                   rows['discipline'], missing['discipline'], 'score.share_of_required_disciplines'),
        _dimension('qualification_compliance', 'Qualification compliance', weights.get('qualification_compliance'),
                   rows['certification'], missing['certification'], 'score.share_of_required_certifications'),
    ]
    for key, title, needed in (
            ('commercial_attractiveness', 'Commercial attractiveness', 'Approved pricing, margin and contract-risk guardrails'),
            ('resource_availability', 'Resource availability', 'Named capacity and mobilisation plan for this bid'),
            ('win_probability', 'Win probability', 'Client relationship and competitive position'),
            ('strategic_value', 'Strategic value', 'Approved target sectors and growth priorities')):
        dimensions.append({'key': key, 'title': title, 'weight': weights.get(key), 'score': None,
                           'rule_id': 'score.internal_input_required', 'status': 'inputs_unknown',
                           'workings': [], 'missing_inputs': [needed]})
    scored = all(item['score'] is not None for item in dimensions)
    total = round(sum(item['score'] * item['weight'] for item in dimensions) / sum(item['weight'] for item in dimensions)) \
        if scored and all(item['weight'] for item in dimensions) else None
    recommendation, rule_id = 'insufficient_evidence', 'recommendation.inputs_missing'
    if total is not None and thresholds:
        recommendation = 'go' if total >= thresholds['go'] else 'no_go' if total < thresholds['review'] else 'review'
        rule_id = 'recommendation.thresholds'
    elif total is not None:
        rule_id = 'recommendation.thresholds_not_approved'
    return {'dimensions': dimensions, 'weighted_total': total, 'recommendation': recommendation,
            'recommendation_rule': rule_id,
            'missing_inputs': [text for item in dimensions for text in item['missing_inputs']]
            + ([] if thresholds else ['Approved Go / No-Go thresholds'])}
