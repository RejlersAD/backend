"""DEC-TP-001/002 tender clause audit and evidence-based release decisions."""
from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re


_MODAL = re.compile(r'\b(?:shall|must|(?:is|are) required to|mandatory)\b', re.I)
_IMPERATIVE = re.compile(r'^\s*(?:[•▪●\uf0b7]\s*)?(?:submit|provide|enclose|attach|complete|sign|include)\b', re.I)
_CONDITION = re.compile(r'\b(?:if|unless|where applicable|where required|as applicable|when required|'
                        r'as required|subject to|in the event)\b', re.I)
_DELIVERABLE = re.compile(r'\b(?:deliverables?|reports?|drawings?|calculations?|registers?|models?|'
                          r'datasheets?|specifications?|studies|schedules?)\b', re.I)
_PARTIAL = re.compile(r'\b(?:shall|must|should|will|and|or|the|a|an|of|for|to|with|by|from|'
                      r'include|submit|provide|as)\s*[,;:]?$', re.I)
_POST_AWARD = re.compile(r'\b(?:after|following|from|upon) (?:the )?(?:contract award|award of (?:the )?contract|'
                         r'notice to proceed|contract execution|effective date)\b', re.I)
_SCOPE = re.compile(r'\b(?:consultant|bidder|tenderer|contractor|supplier|proposer|vendor)\b', re.I)
_REFERENCE = re.compile(r'/attach(?:ment|ments)\b|/hse requirements/|\b(?:AGES|GPE|SPEC|MASTER)[-_]|'
                        r'\bHSE-[A-Z]{2}-ST\d', re.I)
_ROLES = {
    'qs': r'qualification statement|deviation|exception|reservation',
    'personnel': r'curriculum vitae|\bcvs?\b|key personnel|minimum qualification',
    'resources': r'organi[sz]ation chart|staffing|manpower|resources|subcontract',
    'schedule': r'project control|schedule|programme|milestone|progress report|duration',
    'hse': r'\bhse\b|health and safety|environment|hazop|hazid|risk assessment',
    'quality': r'quality|value improvement|nonconformance|inspection and test|\biso 9001\b',
    'execution': r'engineering|\bfeed\b|design|site visit|survey|assessment|scope|technical|deliverable',
}
_POSITIVE = {
    'proposal_content': 'Addressed in proposal content',
    'supporting_evidence': 'Addressed through supporting evidence',
    'approved_qualification': 'Addressed through an approved qualification',
    'engineering_deliverable': 'Addressed through an engineering deliverable',
    'schedule_commitment': 'Addressed through a schedule commitment',
}
_OTHER = {'commercial_workflow': 'Commercial workflow', 'post_award': 'Post-award obligation',
          'not_applicable': 'Not applicable with justification', 'pending_clarification': 'Pending clarification',
          'unresolved_mandatory': 'Unresolved mandatory requirement', 'advisory': 'Advisory requirement'}
DISPOSITIONS = _POSITIVE | _OTHER


def _reference(row):
    return {key: row.get(key) for key in ('id', 'source_id', 'source_identity', 'source_file', 'source_path',
                                          'source_version', 'page', 'source_location', 'clause_location',
                                          'source_offset', 'authority', 'requirement_text')}


def _classification(row, governing, reference_material, role_keys, disciplines, package_paths, rft_titles):
    value = row['requirement_text']
    condition = _CONDITION.search(value)
    mandatory = bool(_MODAL.search(value) or (governing and _IMPERATIVE.search(value)))
    applicability = 'conditional' if condition else 'mandatory' if mandatory else 'advisory'
    if re.search(r'\b(?:invoice|payment terms?|price schedule|pricing|liquidated damages|bid bond)\b', value, re.I):
        kind = 'commercial'
    elif re.search(r'\b(?:submit|enclose|upload|attach|sign)\b.{0,100}\b(?:bid|tender|proposal|submission)\b', value, re.I):
        kind = 'submission_instruction'
    elif _POST_AWARD.search(value):
        kind = 'post_award'
    elif re.search(r'\b(?:contract terms|agreement|indemnif\w*|insurance|warranty|arbitration)\b', value, re.I):
        kind = 'contractual'
    elif _DELIVERABLE.search(value) and re.search(r'\b(?:prepare|deliver|produce|develop|submit|issue|provide)\b', value, re.I):
        kind = 'engineering_deliverable'
    else:
        kind = 'technical_scope'
    role_hits = [role for role, pattern in _ROLES.items() if re.search(pattern, value, re.I)]
    if kind in {'technical_scope', 'engineering_deliverable'} and not role_hits:
        role_hits.append('execution')
    sections = {key for role in role_hits for key in role_keys.get(role, ())}
    comparable = ' '.join(value.casefold().split())
    sections.update(key for key, title in rft_titles if title in comparable)
    matched_disciplines = [name for name, pattern in disciplines.items() if re.search(pattern, value, re.I)]
    packages = set(package_paths.get(row.get('source_path'), ()))
    for code in package_paths.get(None, ()):
        if re.search(rf'(?<!\w){re.escape(code)}(?!\w)', value, re.I):
            packages.add(code)
    fragments = len(re.findall(r'\b\w+\b', value)) < 5 or bool(_PARTIAL.search(value.rstrip('.')))
    context = re.search(r'\b(?:COMPANY|ADNOC(?: ONSHORE)?)\s+(?:shall|will|must)\b', value, re.I)
    subject = _SCOPE.search(value)
    if not row.get('source_id') or not row.get('source_identity'):
        outcome = 'unlinked_candidate'
    elif reference_material and not governing:
        outcome = 'reference_applicability_pending'
    elif fragments:
        outcome = 'incomplete_fragment'
    elif context and not subject and not condition:
        outcome = 'informational_company_statement'
    elif not mandatory and not condition and not re.search(r'\b(?:should|will)\b', value, re.I) and not subject:
        outcome = 'possible_obligation'
    else:
        outcome = 'validated'
    function = {'commercial': 'Commercial', 'contractual': 'Contracts', 'submission_instruction': 'Bid preparation',
                'post_award': 'Project delivery'}.get(kind)
    functions = [function] if function else matched_disciplines or (
        ['Project controls'] if 'schedule' in role_hits else ['Engineering'])
    return {'kind': kind, 'applicability': applicability, 'condition': value[condition.start():] if condition else '',
            'disciplines': matched_disciplines, 'responsible_functions': functions,
            'engineering_deliverable': kind == 'engineering_deliverable', 'package_keys': sorted(packages),
            'suggested_sections': sorted(sections), 'candidate_outcome': outcome,
            'release_required': (mandatory or bool(condition)) and (governing or outcome == 'validated'),
            'governing_source': governing}


def catalogue(active, superseded, config, packages, primary):
    """Retain every candidate and consolidate exact equivalents in the same clause context."""
    paths = defaultdict(set)
    paths[None] = {entry['key'] for entry in packages}
    for package in packages:
        for item in package['items']:
            paths[item.get('source_path')].add(package['key'])
    roles = defaultdict(list)
    governing_paths = set()
    rft_titles = []
    for entry in config['sections']:
        if entry.get('kind') in ('authored', 'evidence'):
            roles[entry.get('evidence_role')].append(entry['key'])
            if entry.get('rft'):
                rft_titles.append((entry['key'], ' '.join(entry['title'].casefold().split())))
        rft = entry.get('rft') or {}
        if rft.get('instruction_source'):
            governing_paths.add(rft['instruction_source'].get('source'))
    disciplines = config.get('deterministic', {}).get('disciplines') or {}
    groups, rows, audit = {}, [], []
    for row in active:
        pathname = row.get('source_path') or row.get('source_file') or ''
        reference = bool(_REFERENCE.search(pathname.replace('\\', '/')))
        # Preserve every standard directive for applicability review. A scope attachment that
        # itself sets bid instructions, or is used by the governing RFT structure, stays binding.
        governing = pathname in governing_paths or (primary(row) and not reference)
        classification = _classification(row, governing, reference, roles, disciplines, paths, rft_titles)
        outcome = classification['candidate_outcome']
        catalog_id = None
        keep = outcome == 'validated' or (outcome != 'informational_company_statement'
                                         and classification['release_required'])
        if keep:
            # Keep decimals, signs, units, case-sensitive technical terms and clause scope intact.
            text = ' '.join(row['requirement_text'].split())
            clause = row.get('clause_location')
            key = (row.get('source_path'), clause, tuple(classification['package_keys']), text)
            if not clause or outcome != 'validated':
                key += (row['id'],)
            existing = groups.get(key)
            if existing is None:
                existing = {**row, **classification, 'source_references': [_reference(row)]}
                groups[key] = existing
                rows.append(existing)
            else:
                existing['source_references'].append(_reference(row))
                outcome = 'duplicate'
            catalog_id = existing['id']
        audit.append(({**_reference(row), **classification} if catalog_id is None else
                      {'id': row['id'], 'source_id': row.get('source_id')}) |
                     {'outcome': outcome, 'requirement_id': catalog_id})
    for row in superseded:
        audit.append({**_reference(row), 'outcome': 'superseded', 'requirement_id': None,
                      'superseded_by': row.get('superseded_by_authority') or []})
    return rows, audit


def source_coverage(sources):
    ledger = []
    for source in sources:
        locations = list(dict.fromkeys(row['location'] for row in source['chunks']))
        counts = dict(source.get('extraction_coverage') or {})
        pages = sorted({int(m.group(1)) for location in locations if (m := re.match(r'Page (\d+)', location))})
        status = source.get('parse_status') or 'unknown'
        ready = status in {'ready', 'extracted'} and not source.get('parse_reason') and bool(locations)
        if pages and 'page_count' not in counts:
            counts.update(page_count=max(pages) if ready else None, pages_processed=pages,
                          pages_failed=[] if ready else None, pages_truncated=[] if ready else None,
                          provenance='cached_page_locations')
        if counts.get('page_count') is not None:
            seen = set(counts['pages_processed']) | set(counts['pages_failed']) | set(counts['pages_truncated'])
            counts['pages_unprocessed'] = sorted(set(range(1, counts['page_count'] + 1)) - seen)
            ready &= not (counts['pages_failed'] or counts['pages_truncated'] or counts['pages_unprocessed'])
        result = 'complete' if ready else 'partial' if locations else 'unavailable'
        ledger.append({key: source.get(key) for key in ('source_key', 'source_id', 'source_name', 'source_path',
                                                        'source_version', 'source_identity', 'folder')} |
                      counts | {'outcome': result, 'issue': source.get('parse_reason') or ('' if ready else status),
                                'format': PurePosixPath(source.get('source_name') or '').suffix.lower(),
                                'locations': locations})
    return ledger


def _default_disposition(requirement):
    kind = requirement['kind']
    if requirement['candidate_outcome'] != 'validated' or requirement['applicability'] == 'conditional':
        return 'pending_clarification'
    if kind == 'commercial':
        return 'commercial_workflow'
    if kind == 'post_award':
        return 'post_award'
    return 'unresolved_mandatory' if requirement['release_required'] else 'advisory'


def valid_review(requirement, review, sections):
    if not isinstance(review, dict) or not review.get('reviewer_id') or not review.get('note'):
        return False
    section = sections.get(review.get('section_key')) or {}
    if (not section.get('approved') or not section.get('requirement_review_basis')
            or review.get('section_basis') != section['requirement_review_basis']):
        return False
    disposition, basis = review.get('disposition'), review.get('basis')
    if section.get('kind') not in {'authored', 'evidence', 'not_applicable'}:
        return False
    if disposition == 'not_applicable':
        return requirement['applicability'] == 'conditional' and basis == requirement['id']
    if disposition in {'pending_clarification', 'unresolved_mandatory'}:
        return basis == requirement['id']
    if disposition in {'commercial_workflow', 'post_award'}:
        return requirement['kind'] == ('commercial' if disposition == 'commercial_workflow' else 'post_award') and bool(basis)
    if disposition == 'supporting_evidence':
        return any(basis == item.get('id') and item.get('reuse_status') != 'pending_approval'
                   for item in section.get('attachments') or [])
    if disposition == 'approved_qualification' and section.get('key') != 'qs':
        return False
    if disposition == 'schedule_commitment' and section.get('key') != 'schedule':
        return False
    if disposition == 'engineering_deliverable' and not requirement['engineering_deliverable']:
        return False
    return disposition in _POSITIVE and any(basis == item.get('id') and item.get('kind') != 'generated'
                                            and str(item.get('text') or '').strip()
                                            for item in section.get('paragraphs') or [])


def update_matrix(content, traceability, previous=()):
    """Derive metrics and dispositions from canonical requirements and current proposal evidence."""
    prior = {row['requirement_id']: row.get('review') for row in previous}
    sections = {item['key']: item for item in content['sections']}
    matrix = []
    for requirement in content['requirement_matrix']:
        rid = requirement['id']
        where = sorted(traceability.get(rid) or [])
        review = prior.get(rid)
        verified = valid_review(requirement, review, sections)
        disposition = review['disposition'] if verified else _default_disposition(requirement)
        resolved = verified and disposition in (_POSITIVE.keys() | {'commercial_workflow', 'post_award', 'not_applicable'})
        if verified and disposition in _POSITIVE:
            where = sorted(set(where) | {review['section_key']})
        matrix.append({'requirement_id': rid, 'proposal_section': where[0] if where else '', 'sections': where,
                       'suggested_sections': requirement['suggested_sections'], 'disposition': disposition,
                       'compliance_status': DISPOSITIONS[disposition], 'review': review if verified else None,
                       'release_required': requirement['release_required'], 'release_resolved': resolved,
                       'substantively_addressed': verified and disposition in _POSITIVE,
                       'authority': requirement.get('authority') or '', 'evidence_reference': [review['basis']] if verified else [],
                       'review_note': review['note'] if verified else ''})
    content['compliance_matrix'] = matrix
    audit = content['requirement_normalization']['audit']
    counts = Counter(item['outcome'] for item in audit)
    coverage = content['requirement_coverage']
    coverage.update(raw_candidates=len(audit), validated_requirements=counts['validated'] + counts['duplicate'],
                    consolidated_requirements=len(matrix), requirements=len(matrix),
                    incomplete_fragments=counts['incomplete_fragment'],
                    reference_applicability_pending=counts['reference_applicability_pending'],
                    active_mandatory=sum(row['release_required'] and row['applicability'] == 'mandatory'
                                         for row in content['requirement_matrix']),
                    active_conditional=sum(row['release_required'] and row['applicability'] == 'conditional'
                                           for row in content['requirement_matrix']),
                    mapped_requirements=sum(bool(row['sections']) for row in matrix),
                    substantively_addressed=sum(row['substantively_addressed'] for row in matrix),
                    unresolved_mandatory=sum(row['release_required'] and not row['release_resolved']
                                             and requirement['applicability'] == 'mandatory'
                                             for requirement, row in zip(content['requirement_matrix'], matrix)),
                    unresolved_release_requirements=sum(row['release_required'] and not row['release_resolved']
                                                        for row in matrix),
                    superseded_requirements=counts['superseded'], duplicate_requirements=counts['duplicate'])
    coverage['addressed'] = coverage['substantively_addressed']
    from .proposal_commitments import commitment_coverage

    content['engineering_commitments'] = commitment_coverage(content['requirement_matrix'], content['sections'], matrix)
