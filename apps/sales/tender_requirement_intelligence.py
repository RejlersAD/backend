"""DEC-TP-001/002 tender clause audit and evidence-based release decisions."""
from collections import Counter, defaultdict
from pathlib import PurePosixPath
import re


_MODAL = re.compile(r'\b(?:shall|must|(?:is|are) required to|mandatory)\b', re.I)
_IMPERATIVE = re.compile(r'^\s*(?:[•▪●\uf0b7]\s*)?(?:submit|provide|enclose|attach|complete|sign|include)\b', re.I)
_CONDITION = re.compile(r'\b(?:if|unless|where applicable|where required|as applicable|when required|'
                        r'as required|subject to|in the event|on request|upon request|may request|'
                        r'when requested|where requested|at the request of)\b', re.I)
_DELIVERABLE = re.compile(r'\b(?:deliverables?|reports?|drawings?|calculations?|registers?|models?|'
                          r'datasheets?|specifications?|studies|schedules?)\b', re.I)
_PARTIAL = re.compile(r'\b(?:shall|must|should|will|and|or|the|a|an|of|for|to|with|by|from|'
                      r'include|submit|provide|as)\s*[,;:]?$', re.I)
_POST_AWARD = re.compile(r'\b(?:after|following|from|upon) (?:the )?(?:contract award|award of (?:the )?contract|'
                         r'notice to proceed|contract execution|effective date)\b', re.I)
_SCOPE = re.compile(r'\b(?:consultant|bidder|tenderer|contractor|supplier|proposer|vendor)\b', re.I)
# Reference material enclosed with a tender: its attachment / HSE folders, and files named by a
# client standard code ("XXXX-GL-13-002", "XXX-OH-ST07", "XXXX-SD-QAQC-001") or by a drawing /
# document number alone ("XXXXX-03-80-08-0104"). Read from the names, no client prefixes fixed.
_REFERENCE = re.compile(r'(?:^|/)attach(?:ment|ments)\b|(?:^|/)hse requirements/', re.I)
_REFERENCE_CODE = re.compile(r'(?:^|/)(?:[A-Z]{2,6}-){2,3}[A-Z]{0,4}\d{2,4}\b|(?:^|/)[A-Z]{2,8}[-_]\d{2}-\d{2}-\d{2}-\d{4}', re.I)
_SCOPE_FILE = re.compile(r'\b(?:tor|sow|scope of work|terms of reference)\b', re.I)   # a package's own scope document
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
_OTHER = {'confirmed_gap': 'Confirmed missing technical response',
          'commercial_workflow': 'Commercial workflow', 'post_award': 'Post-award obligation',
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
    optional = re.search(r'\b(?:optional|at (?:the )?(?:bidder|tenderer).s option)\b', value, re.I)
    applicability = ('conditional' if condition else 'mandatory' if mandatory else
                     'optional' if optional else 'advisory')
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
    revision = re.search(r'\brev(?:ision)?\.?\s+[A-Z]\.?$', value, re.I)
    fragments = len(re.findall(r'\b\w+\b', value)) < 5 or bool(not revision and _PARTIAL.search(value.rstrip('.')))
    # A statement of what the client does ("COMPANY shall …"), whatever the tender calls the client.
    context = re.search(r'\b(?:COMPANY|OWNER|EMPLOYER|CLIENT|PURCHASER)\s+(?:shall|will|must)\b', value)
    subject = _SCOPE.search(value)
    if not row.get('source_id') or not row.get('source_identity'):
        outcome = 'unlinked_candidate'
    elif row.get('client_answer'):
        outcome = 'validated' if not fragments else 'incomplete_fragment'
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
            'release_required': bool(row.get('client_answer') or (outcome == 'incomplete_fragment' and mandatory) or (
                (mandatory or condition or optional) and (governing or outcome == 'validated'))),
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
        posix = pathname.replace('\\', '/')
        reference = bool(_REFERENCE.search(posix) or (_REFERENCE_CODE.search(posix)
                                                      and not _SCOPE_FILE.search(PurePosixPath(posix).name)))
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
    if requirement['candidate_outcome'] != 'validated' or requirement['applicability'] in ('conditional', 'optional'):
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
        return requirement['applicability'] in ('conditional', 'optional') and basis == requirement['id']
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
    paragraph = next((item for item in section.get('paragraphs') or []
                      if basis == item.get('id') and item.get('kind') != 'generated'), None)
    text = str((paragraph or {}).get('text') or '').strip()
    if disposition not in _POSITIVE or not text:
        return False
    if disposition == 'approved_qualification':
        return True
    from proposal_engine.response_check import compatible_constraints

    return compatible_constraints(requirement['requirement_text'], text)


_CLIENT_DUTY = re.compile(r'^(?:the\s+)?(?:company|client|employer|purchaser|owner)\s+'
                          r'(?:shall|will|must|is responsible for)\b', re.I)


def reconcile_analysis(requirements, analysis, sections, client=''):
    """Bring the selected analysis's source roles and targets into the version, not its decisions."""
    from proposal_engine.method_match import client_names

    from .tailored_authoring import annual_staff_statement, clarification_controls

    annual = clarification_controls(requirements).get('annual_staff')
    annual_sources = [r for r in requirements if annual and annual['text'] and r['id'] in annual['answers']]
    by_id = {r['id']: r for r in analysis.get('matrix') or [] if r.get('id')}
    targets = {str(s['number']): s['key'] for s in sections if s.get('number')}
    client = ' '.join(str(client or '').split())
    names = client_names(client)
    actor = re.compile(r'(?:^|,\s+|\d+\)\s+)(?:the\s+)?(?:' + '|'.join(re.escape(name) for name in names) +
                       r')\s+(?:end user\s+)?(?:shall|will|must)\b', re.I) if names else None
    conditional_clauses = set()
    for requirement in requirements:
        text = requirement['requirement_text']
        if ((actor and actor.search(text)) or _CLIENT_DUTY.match(text)) and not _SCOPE.search(text):
            requirement['client_responsibility'] = True
        item = by_id.get(requirement['id'])
        if not item or (item.get('source'), item.get('page')) != (
                requirement.get('source_path') or requirement.get('source_file'), requirement.get('page')):
            continue
        requirement['source_role'] = item.get('part')
        clause = (item.get('source'), item.get('page'), requirement.get('clause_location'))
        if item.get('part') == 'scope' and all(clause):
            if requirement.get('applicability') == 'conditional':
                conditional_clauses.add(clause)
            elif clause in conditional_clauses and re.search(r'\b(?:such|these|those|said)\s+'
                                                             r'(?:personnel|staff|services|works?|activities)\b', text, re.I):
                requirement['conditional_context'] = True
        if annual_sources and item.get('part') == 'scope' and annual_staff_statement(text):
            packages = set(requirement.get('package_keys') or [])
            related = [r['id'] for r in annual_sources if not r.get('package_keys')
                       or packages.intersection(r['package_keys'])]
            if related:
                requirement['clarification_review'] = related
        requirement['evidence_needed'] = item.get('evidence_needed') or []
        key = targets.get(str(item.get('section_number') or ''))
        if key:
            requirement['suggested_sections'] = list(dict.fromkeys([key, *requirement['suggested_sections']]))


def _review_group(requirement, row):
    if row['release_resolved']:
        return 'Reviewed'
    if (requirement.get('candidate_outcome') == 'possible_obligation'
            and requirement['applicability'] == 'optional' and not row['review']):
        return 'Optional services'
    if (requirement.get('candidate_outcome') != 'validated'
            or (row['disposition'] == 'pending_clarification' and row['review'])):
        return 'Check source and applicability'
    if requirement.get('client_answer') or requirement.get('amended_by_authority') or requirement.get('clarification_review'):
        return 'Client clarifications and amendments'
    text = requirement['requirement_text']
    if requirement.get('client_responsibility') or (_CLIENT_DUTY.match(text) and not _SCOPE.search(text)):
        return 'Client responsibilities'
    role = requirement.get('source_role')
    if role in ('contract', 'commercial', 'client_standard'):
        return {'contract': 'Contract review', 'commercial': 'Commercial review',
                'client_standard': 'Client procedures and standards'}[role]
    kind = requirement['kind']
    if kind in ('commercial', 'contractual', 'post_award'):
        return {'commercial': 'Commercial review', 'contractual': 'Contract review',
                'post_award': 'Post-award obligations'}[kind]
    applicability = requirement['applicability']
    if requirement.get('conditional_context'):
        return 'Conditional context: verify the trigger'
    if applicability in ('conditional', 'optional'):
        return 'Conditional requirements' if applicability == 'conditional' else 'Optional services'
    evidence = set(requirement.get('evidence_needed') or [])
    if 'Signed client form' in evidence:
        return 'Submission instructions and forms'
    if evidence - {'Schedule', 'Procedure or plan'} or re.search(r'\bcompany profile\b', text, re.I):
        return 'Company evidence review'
    if kind == 'submission_instruction' or role in ('instructions', 'form'):
        return 'Submission instructions and forms'
    if not row['release_required']:
        return 'Advisory items'
    if row['constraint_review']:
        return 'Check quantities, timing, formats or exclusions'
    if row['response_status'] == 'answered':
        return 'Draft responses awaiting verification'
    if row['response_status'] == 'partial':
        return 'Partly addressed: approach incomplete'
    if re.search(r'\b(?:following|below|as follows)\s*[:.]?$|:\s*$', text, re.I):
        return 'Check source and applicability'
    if re.search(r'\b(?:contract rates?|at (?:the )?contractor[’\']s expense|without escalation)\b', text, re.I):
        return 'Commercial review'
    if (role != 'scope' or applicability != 'mandatory' or kind not in ('technical_scope', 'engineering_deliverable')
            or re.search(r'\b(?:optional|at (?:the )?(?:bidder|tenderer).s option)\b', text, re.I)):
        return 'Check source and applicability'
    return None


def update_matrix(content, traceability, previous=(), *, responses=None):
    """Derive metrics and dispositions from canonical requirements and current proposal evidence."""
    prior = {row['requirement_id']: row for row in previous}
    tailored = bool((content.get('build_meta') or {}).get('tailored'))
    sections = {item['key']: item for item in content['sections']}
    matrix = []
    for requirement in content['requirement_matrix']:
        rid = requirement['id']
        where = sorted(traceability.get(rid) or [])
        previous_row = prior.get(rid, {})
        review = previous_row.get('review')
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
        if tailored:
            # A review changes the disposition, not the last rendered text. Edits supply fresh matches.
            if responses is None:
                match = {'status': previous_row.get('response_status'), 'response': previous_row.get('response_excerpt'),
                         'constraint_review': previous_row.get('constraint_review'),
                         'possible_coverage': previous_row.get('possible_coverage')}
            else:
                match = responses.get(rid, {})
            status = match.get('status') if match.get('status') in ('answered', 'partial') else 'needs_checking'
            row = matrix[-1]
            row.update(response_status=status,
                       response_label={'answered': 'Draft match', 'partial': 'Partly addressed'}.get(status,
                                                                                                   'Needs checking'),
                       response_excerpt=match.get('response') or '',
                       possible_coverage=match.get('possible_coverage'),
                       constraint_review=bool(match.get('constraint_review')))
            group = _review_group(requirement, row)
            row['can_confirm_gap'] = group is None
            row['review_group'] = group or ('Possible existing coverage: verify the passage' if row['possible_coverage']
                                            else 'Technical scope: check coverage and applicability')
            gap_section = sections.get((review or {}).get('section_key')) or {}
            if (responses is None and row['can_confirm_gap'] and review and review.get('disposition') == 'confirmed_gap'
                    and review.get('basis') == rid and review.get('reviewer_id') and review.get('note')
                    and gap_section.get('kind') == 'authored' and not gap_section.get('approved')
                    and review.get('section_basis') and review['section_basis'] == gap_section.get('requirement_review_basis')):
                row.update(disposition='confirmed_gap', compliance_status=DISPOSITIONS['confirmed_gap'],
                           review_group='Confirmed missing technical responses', review=review,
                           review_note=review['note'], can_confirm_gap=False)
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
    if tailored:
        matched = sum(row['response_status'] == 'answered' for row in matrix)
        partial = sum(row['response_status'] == 'partial' for row in matrix)
        coverage.update(answered=matched, partial=partial, needs_checking=len(matrix) - matched - partial,
                        confirmed_gaps=sum(row['disposition'] == 'confirmed_gap' for row in matrix),
                        review_groups=dict(Counter(row['review_group'] for row in matrix)),
                        unmatched_groups=dict(Counter(row['review_group'] for row in matrix
                                                      if row['response_status'] == 'needs_checking')),
                        source_review=sum(not item.get('requirement_id') and item['outcome'] in (
                            'incomplete_fragment', 'possible_obligation', 'unlinked_candidate',
                            'reference_applicability_pending') for item in audit),
                        audit_outcomes=dict(counts))
    from .proposal_commitments import commitment_coverage

    content['engineering_commitments'] = commitment_coverage(content['requirement_matrix'], content['sections'], matrix)
