"""Validation boundary for immutable technical-proposal workspace versions."""
from copy import deepcopy

from rest_framework.exceptions import ValidationError

from .local_proposal import FOLDER_SECTION_TITLES, SECTION_TITLES, validate_publication


_TOP_LEVEL_FIELDS = {
    'title', 'template_version', 'client_name', 'opportunity_title',
    'opportunity_reference', 'proposal_number', 'revision', 'issue_date',
    'analysis_status', 'source_snapshot', 'selected_source_keys',
    'requirement_coverage', 'requirement_matrix', 'normalized_requirement_matrix',
    'requirement_normalization', 'compliance_matrix', 'traceability_matrix',
    'evidence_registry', 'publication_validation', 'sections', 'document_registry',
    'amendments', 'requirements_included', 'requirements_truncated',
    'build_meta', 'build_findings', 'build_inventory',
    # Tender Bulletin precedence (DEC-TP-001): bulletins applied and requirements they replaced.
    'tender_bulletins', 'superseded_requirements',
    # Reviewer header/footer lines (effective, and the reviewer's override) for the rendered pages.
    'layout', 'layout_override', 'engineering_commitments',
    # Signature and company stamp switch ({'place': bool, 'by', 'at'}; default OFF), kept by later versions.
    'signing',
    # RADAI_PROPOSAL_RULES §14 check of this version (review screen only; always "For Review").
    'rules_check',
}


def _validate_plain_text(value, field, limit=100_000):
    if not isinstance(value, str) or len(value) > limit or '\x00' in value:
        raise ValidationError({field: f'Use plain text of at most {limit} characters.'})
    return value


def _validate_content(content, *, prior=None, section_review=False):
    if not isinstance(content, dict) or set(content) - _TOP_LEVEL_FIELDS:
        raise ValidationError({'content': 'The technical proposal workspace contains unsupported fields.'})
    signing = content.get('signing')
    if signing is not None and (not isinstance(signing, dict) or set(signing) not in ({'place'}, {'place', 'by', 'at'})
                                or not isinstance(signing['place'], bool)
                                or not all(isinstance(signing.get(key, ''), str) for key in ('by', 'at'))):
        raise ValidationError({'signing': 'The signature and stamp switch is {"place": true or false, '
                                          '"by": who, "at": when}.'})
    result = deepcopy(content)
    required = (
        'template_version', 'proposal_number', 'revision', 'analysis_status',
        'source_snapshot', 'selected_source_keys', 'requirement_coverage',
        'requirement_matrix', 'normalized_requirement_matrix',
        'requirement_normalization', 'compliance_matrix', 'traceability_matrix',
        'evidence_registry', 'sections', 'document_registry',
    )
    missing = [field for field in required if field not in result]
    if missing:
        raise ValidationError({'content': f'Missing proposal workspace fields: {", ".join(missing)}'})
    template_version = result.get('template_version')
    if prior is not None and result.get('build_meta') != prior.get('build_meta'):
        raise ValidationError({'build_meta': 'Regenerate a new proposal revision for source changes.'})
    dynamic = False
    if template_version == 'rejlers_authored_v1':
        from proposal_engine.authored import review_units
        from .proposal_engine_service import version_config

        cfg = version_config(result)
        dynamic = cfg.get('rft_driven', False)
        template_titles = review_units(cfg)
    else:
        template_titles = {
            'neutral_13_section_v1': SECTION_TITLES,
            'folder_pipeline_v1': FOLDER_SECTION_TITLES,
        }.get(template_version)
    if template_titles is None:
        raise ValidationError({'template_version': 'Unsupported proposal template version.'})
    sections = result.get('sections')
    if not isinstance(sections, list) or len(sections) != len(template_titles):
        raise ValidationError({
            'sections': f'The proposal must contain all {len(template_titles)} controlled sections.',
        })
    expected = set(template_titles)
    actual = set()
    ordered = []
    governed = {row['key']: row for row in cfg['sections']} if dynamic else {}
    previous_sections = {row['key']: row for row in prior.get('sections', [])} if dynamic and prior else {}
    for section in sections:
        if not isinstance(section, dict):
            raise ValidationError({'sections': 'Each section must be an object.'})
        key, title = section.get('key'), section.get('title')
        if (key, title) not in expected or (key, title) in actual:
            raise ValidationError({'sections': 'Section keys and titles must match the controlled template.'})
        actual.add((key, title))
        ordered.append((key, title))
        if dynamic:
            spec = governed[key]
            if (any(section.get(field) != spec.get(field, 1 if field == 'depth' else None)
                    for field in ('kind', 'rft', 'parent', 'depth'))
                    or (spec.get('rft') and section.get('custom_title'))):
                raise ValidationError({'sections': 'Section hierarchy and titles must match the governing RFT.'})
            if previous_sections and section.get('attachments') != previous_sections[key].get('attachments'):
                raise ValidationError({'sections': 'Enclose evidence in a new rendered revision before approval.'})
        _validate_plain_text(title, 'sections.title', 255)
        if not isinstance(section.get('paragraphs'), list):
            raise ValidationError({'sections': 'Each section requires a paragraph list.'})
        for paragraph in section['paragraphs']:
            if not isinstance(paragraph, dict):
                raise ValidationError({'sections': 'Each paragraph must be an object.'})
            _validate_plain_text(paragraph.get('text', ''), 'paragraph.text')
            if not isinstance(paragraph.get('requirement_ids'), list) or not isinstance(
                paragraph.get('evidence_ids'), list,
            ):
                raise ValidationError({'sections': 'Paragraph traceability lists are required.'})
    if actual != expected or (dynamic and ordered != list(template_titles)):
        raise ValidationError({'sections': 'The proposal must preserve the controlled section sequence.'})

    for field in (
        'selected_source_keys', 'requirement_matrix', 'normalized_requirement_matrix',
        'compliance_matrix', 'traceability_matrix', 'document_registry',
    ):
        if not isinstance(result.get(field), list):
            raise ValidationError({field: 'Use a list.'})
    for field in ('tender_bulletins', 'superseded_requirements'):   # optional: versions before DEC-TP-001 TBs
        if field in result and not isinstance(result[field], list):
            raise ValidationError({field: 'Use a list.'})
    if not isinstance(result.get('evidence_registry'), dict):
        raise ValidationError({'evidence_registry': 'Use an object keyed by evidence ID.'})
    intelligence = isinstance(result.get('requirement_coverage'), dict) and (
        result['requirement_coverage'].get('schema') == 'tender_intelligence_v1')
    if prior is not None:
        immutable = (
            'proposal_number', 'revision', 'source_snapshot', 'selected_source_keys',
            'requirement_matrix', 'normalized_requirement_matrix', 'requirement_normalization',
            'requirement_coverage', 'document_registry', 'build_meta',
            'build_findings', 'build_inventory',
        )
        for field in immutable:
            if intelligence and section_review and field == 'requirement_coverage':
                continue  # only the internal review command can recompute disposition counts
            if result.get(field) != prior.get(field):
                raise ValidationError({field: 'Regenerate a new proposal revision for source changes.'})
        old_compliance = {
            item.get('requirement_id'): item
            for item in prior.get('compliance_matrix') or []
            if isinstance(item, dict)
        }
        new_sections = {item['key']: item for item in sections}
        for item in [] if intelligence and section_review else result.get('compliance_matrix') or []:
            previous = old_compliance.get(item.get('requirement_id'))
            if previous is not None and item != previous:
                affected = {
                    value for value in (
                        previous.get('proposal_section'), item.get('proposal_section')
                    ) if value
                }
                if any(new_sections.get(key, {}).get('approved') for key in affected):
                    raise ValidationError(
                        {'compliance_matrix': 'Compliance changes require re-approval of every affected section.'}
                    )

    requirement_ids = {
        item.get('id') for item in result['requirement_matrix']
        if isinstance(item, dict) and item.get('id')
    }
    evidence_ids = set(result['evidence_registry'])
    result['publication_validation'] = validate_publication(
        sections,
        result.get('compliance_matrix') or [],
        result.get('traceability_matrix') or [],
        requirement_ids=requirement_ids,
        evidence_ids=evidence_ids,
        requirements=result['requirement_matrix'],
        build_findings=result.get('build_findings'),
        section_titles=template_titles,
        rft_driven=dynamic,
        tender_intelligence=intelligence,
    )
    if dynamic:
        from .company_evidence import invalid_enclosures

        if (result.get('build_meta') or {}).get('technical_issues'):
            result['publication_validation']['blockers'].append('technical_response_conflict')
            result['publication_validation']['ready'] = False
        if (result.get('build_meta') or {}).get('open_forms'):
            result['publication_validation']['blockers'].append('client_form_incomplete')
            result['publication_validation']['ready'] = False
        if (result.get('build_meta') or {}).get('open_fields'):
            result['publication_validation']['blockers'].append('proposal_fields_incomplete')
            result['publication_validation']['ready'] = False
        if invalid_enclosures(sections):
            result['publication_validation']['blockers'].append('company_evidence_no_longer_valid')
            result['publication_validation']['ready'] = False
        if (result.get('build_meta') or {}).get('missing_sections'):
            result['publication_validation']['blockers'].append('mandatory_evidence_missing')
            result['publication_validation']['ready'] = False
        if any(item.get('reuse_status') == 'pending_approval' for section in sections if section.get('kind') != 'letter'
               for item in section.get('attachments') or []):
            result['publication_validation']['blockers'].append('historical_evidence_approval_required')
            result['publication_validation']['ready'] = False
        if not requirement_ids or result.get('requirements_truncated'):
            result['publication_validation']['blockers'].append('tender_requirement_coverage_incomplete')
            result['publication_validation']['ready'] = False
        if intelligence and any(item.get('outcome') != 'complete' for item in
                                result['requirement_coverage'].get('source_processing', [])):
            result['publication_validation']['blockers'].append('tender_source_processing_incomplete')
            result['publication_validation']['ready'] = False
        if intelligence and any(not item.get('applied') for item in result.get('amendments') or []):
            result['publication_validation']['blockers'].append('tender_amendment_unresolved')
            result['publication_validation']['ready'] = False
        # The printed PDF failed its acceptance check (proposal_engine.acceptance).
        acceptance = (result.get('build_meta') or {}).get('acceptance')
        if acceptance and not acceptance.get('passed'):
            result['publication_validation']['blockers'].append('pdf_acceptance_failed')
            result['publication_validation']['ready'] = False
    return result
