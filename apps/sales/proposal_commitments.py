"""Draft explicit bidder commitments and retain the detailed tender linkage (DEC-TP-001/002)."""
from collections import defaultdict
import re


_ACTOR = re.compile(r'^(?:the\s+)?(?:consultant|bidder|tenderer|contractor)\s+(?:shall|must)\s+(.+)$', re.I)
_ACTION = re.compile(r'^(?:review|verify|prepare|submit|develop|perform|issue|update|provide|establish|maintain|'
                     r'evaluate|document|conduct|complete|carry out|identify|assess|design)\b', re.I)
_OPEN_END = re.compile(r'\b(?:and|or|with|include|to|for|the|of|by|from)\.?$', re.I)
_SUBJECTS = {
    'Safety studies and risk controls': r'\b(?:hazop|hazid|simops|psher|sil|hse|risk assessment|safety)\b',
    'Site data and existing conditions': r'\b(?:site visit|survey|data collection|as[- ]built|existing facilit)\w*',
    'Quality verification and value improvement': r'\b(?:quality|inspection and test|value improvement|verification|audit)\b',
    'Schedule and progress control': r'\b(?:schedule|progress|milestone|programme|planning)\b',
    'Interfaces and tie-ins': r'\b(?:tie[- ]ins?|interfaces?|battery limits|shutdowns?)\b',
    'Engineering deliverables and records': r'\b(?:deliverables?|drawings?|datasheets?|reports?|specifications?|registers?)\b',
    'Resources and specialist services': r'\b(?:personnel|resources|subcontractors?|specialists?)\b',
    'Engineering scope and design': r'\b(?:feed|design|engineering|calculations?|equipment)\b',
}


def subject(value):
    return next((name for name, pattern in _SUBJECTS.items() if re.search(pattern, value, re.I)),
                'Other tender obligations')


def response_text(requirement):
    """Recast an explicit, complete obligation without replacing details or resolving applicability."""
    if (requirement['candidate_outcome'] != 'validated' or not requirement['governing_source']
            or requirement['applicability'] != 'mandatory' or requirement['kind'] in {'commercial', 'contractual', 'post_award'}
            or requirement.get('amended_by_authority')):
        return ''
    value = ' '.join(requirement['requirement_text'].split())
    match = _ACTOR.fullmatch(value)
    if not match or not value.endswith('.') or len(value) > 480 or _OPEN_END.search(value):
        return ''
    action = match.group(1)
    if not _ACTION.match(action) or re.search(r'\bQ-?\d{6}\b', action):
        return ''
    return f'Rejlers will {action[0].lower() + action[1:]}'


def engineering_responses(requirements, limit, *, group_by_subject=True):
    blocks, seen = [], set()
    for row in requirements:
        response = response_text(row)
        topic = subject(row['requirement_text']) if group_by_subject else response.casefold()
        if not response or topic in seen:
            continue
        seen.add(topic)
        blocks.append({'type': 'paragraph', 'text': response, 'citations': [row['id']], 'source': 'tender_commitment'})
        if len(blocks) >= limit:
            break
    return blocks


def commitment_coverage(requirements, sections, compliance):
    """Group obligations for engineering review. The requirement ID resolves every original citation."""
    groups = defaultdict(list)
    responses = defaultdict(list)
    reviewed = {row['requirement_id'] for row in compliance if row['substantively_addressed']}
    for section in sections:
        blocks = [b for b in section.get('blocks', []) if b['type'] not in {'heading', 'part'}]
        for block, paragraph in zip(blocks, section.get('paragraphs', [])):
            if block.get('source') == 'tender_commitment':
                for identifier in paragraph['requirement_ids']:
                    responses[identifier].append({'section_key': section['key'], 'paragraph_id': paragraph['id'],
                                                  'response_type': 'proposal_narrative', 'text': paragraph['text']})
    archives = {section['key']: [{'id': item['id'], 'type': 'historical_proposal_annex', 'name': item['name'],
                                  'reuse_status': item['reuse_status']}
                                 for item in section.get('attachments') or [] if item.get('reuse_status') == 'pending_approval']
                for section in sections}
    for row in requirements:
        groups[(tuple(row['package_keys']), tuple(row['disciplines']), subject(row['requirement_text']), row['kind'],
                tuple(row['suggested_sections']), row['engineering_deliverable'])].append(row)
    result = []
    for (packages, disciplines, topic, kind, sections, deliverable), rows in sorted(groups.items()):
        unresolved = [row['id'] for row in rows if row['release_required'] and row['id'] not in reviewed
                      and row['id'] not in responses]
        result.append({'packages': list(packages), 'disciplines': list(disciplines), 'subject': topic, 'kind': kind,
                       'sections': list(sections), 'deliverable': deliverable,
                       'supporting_evidence_pending': [item for key in sections for item in archives.get(key, [])],
                       'requirement_ids': [row['id'] for row in rows],
                       'draft_responses': {row['id']: responses[row['id']] for row in rows if row['id'] in responses},
                       'reviewed_requirement_ids': [row['id'] for row in rows if row['id'] in reviewed],
                       'requirements_without_specific_response': unresolved})
    return {'groups': result, 'metrics': {'groups': len(result), 'authored_response_requirements': len(responses),
                                          'reviewer_verified_requirements': len(reviewed),
                                          'release_requirements_without_specific_response': sum(
                                              len(row['requirements_without_specific_response']) for row in result)}}
