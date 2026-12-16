"""Technical Proposal Review and Compliance Summary (DEC-TP-001, Thomas specification gap 4).

One summary for the internal review of a technical proposal, built from what RADAI recorded
(the latest proposal version, its tender bulletins, compliance matrix and findings) and from a
live, write-free check of the Technical Proposal folder. It states facts and open items; it
does not judge compliance on the reviewer's behalf.

Headings follow Thomas's specification: documents reviewed and updated, retained, not
applicable, not updated (with the reason); RFT and TB requirements incorporated; missing
information; deviations, risks and unresolved clarifications.
"""
from __future__ import annotations

MISSING_CODES = {'OPEN_POINT', 'META_MISSING', 'EVIDENCE_REQUIRED', 'SECTION_NOT_DRAFTED', 'SECTION_NO_SOURCE',
                 'TEMPLATE_FACT_NOT_FOUND', 'REGISTER_NOT_FOUND', 'REGISTER_NOT_DRAFTED', 'REGISTER_EMPTY',
                 'PLANNING_NOT_CONNECTED', 'TEMPLATE_FILE_TOO_LARGE', 'EDITORIAL_REVIEW_REQUIRED',
                 'TENDER_CLAUSE_NOT_FOUND', 'SECTIONS_NOT_DRAFTED', 'REQUIRED_SECTION_MISSING'}
CLARIFICATION_CODES = {'TB_AMENDMENT_UNRESOLVED', 'REQUIREMENT_NOT_ADDRESSED', 'CLIENT_NAME_MISMATCH',
                       'SCOPE_PACKAGE_UNCONFIRMED', 'SOF_PHASE_ROW_CHECK', 'SOF_AMOUNT_IN_TEXT'}


def _finding_rows(findings, codes=None, exclude=()):
    rows = []
    for item in findings:
        if codes is not None and item.get('code') not in codes:
            continue
        if item.get('code') in exclude:
            continue
        rows.append({'severity': item.get('severity'), 'code': item.get('code'), 'message': item.get('message'),
                     'section': item.get('section') or ''})
    return rows


def review_summary(actor, quote_id):
    """The summary as data, with a Markdown rendering under 'markdown'."""
    from rest_framework.exceptions import PermissionDenied, ValidationError

    from .opportunity_workspace import WorkspaceAPIError
    from .proposal_folder_update import update_technical_proposal_folder
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    content = latest.content if latest else {}
    findings = list(content.get('build_findings') or [])

    folder, folder_note = None, ''
    try:
        folder = update_technical_proposal_folder(actor, quote.pk)
    except ValidationError as error:
        folder_note = '; '.join(str(value) for values in (error.detail.values() if isinstance(error.detail, dict)
                                                           else [error.detail]) for value in
                                (values if isinstance(values, list) else [values]))
    except (PermissionDenied, WorkspaceAPIError):
        folder_note = 'The Technical Proposal folder could not be read with your access.'
    documents = {'updated': [], 'retained': [], 'not_applicable': [], 'not_updated': []}
    if folder:
        findings += folder['findings']
        for item in folder['files']:
            entry = {'path': item['path'], 'note': item.get('note') or ''}
            if item['status'] == 'updated':
                entry['changes'] = len(item.get('changes') or [])
                documents['updated'].append(entry)
            elif item['status'] == 'retained' and item.get('stored_version'):
                entry['note'] = f"updated for this bid (version {item['stored_version']})"
                documents['updated'].append(entry)
            elif item['status'] == 'retained':
                documents['retained'].append(entry)
            elif item['status'] in ('not_applicable', 'excluded'):
                documents['not_applicable'].append(entry)
            else:   # stale PDF twins, PDFs and other files that cannot be edited, failures
                entry['note'] = entry['note'] or item['status'].replace('_', ' ')
                documents['not_updated'].append(entry)

    matrix = content.get('compliance_matrix') or []
    requirements = {
        'total': len(matrix),
        'addressed': sum(1 for row in matrix if row.get('compliance_status') == 'Addressed'),
        'to_be_confirmed': [{'requirement_id': row['requirement_id'], 'authority': row.get('authority') or ''}
                            for row in matrix if row.get('compliance_status') != 'Addressed'],
        'from_bulletins': sum(1 for row in matrix if str(row.get('authority') or '').startswith('Tender Bulletin')),
        'amended_by_bulletins': sum(1 for row in matrix if row.get('amended_by')),
        'truncated': bool(content.get('requirements_truncated')),
    }
    amendments = content.get('amendments') or []
    figures = [{'caption': block.get('text') or block.get('caption'), 'source': block.get('source'),
                'page': block.get('page'), 'section': section.get('title')}
               for section in content.get('sections') or [] for block in section.get('blocks') or []
               if block.get('type') == 'figure']
    blockers = list((content.get('publication_validation') or {}).get('blockers') or [])
    summary = {
        'proposal': {
            'quote_ref': quote.deal.deal_code, 'title': quote.deal.deal_name,
            'client': content.get('client_name') or quote.client.company_name,
            'proposal_number': quote.quote_number, 'version': latest.version if latest else None,
            'submission_due': quote.deal.submission_due_date.isoformat() if quote.deal.submission_due_date else None,
            'technical_proposal_folder': (folder or {}).get('folder') or '',
            'drafted_with': 'AI writer' if (content.get('build_meta') or {}).get('author_mode', 'ai') == 'ai'
            else 'no AI (approved company text and quoted tender clauses)',
        },
        'documents': documents, 'folder_note': folder_note,
        'tender_bulletins': content.get('tender_bulletins') or [],
        'amendments': {'applied': [a for a in amendments if a.get('applied')],
                       'unresolved': [a for a in amendments if not a.get('applied')]},
        'superseded_requirements': content.get('superseded_requirements') or [],
        'requirements': requirements,
        'figures': figures,
        'missing_information': _finding_rows(findings, MISSING_CODES),
        'clarifications': _finding_rows(findings, CLARIFICATION_CODES),
        'risks_and_deviations': [row for row in _finding_rows(findings, exclude=MISSING_CODES | CLARIFICATION_CODES)
                                 if row['severity'] in ('ERROR', 'WARN')],
        'blockers': blockers,
    }
    if latest is None:
        summary['missing_information'].insert(0, {'severity': 'ERROR', 'code': 'NO_PROPOSAL_VERSION', 'section': '',
                                                   'message': 'No technical proposal has been generated yet.'})
    summary['markdown'] = render_markdown(summary)
    return summary


def _table(rows, columns):
    if not rows:
        return ['None.', '']
    out = ['| ' + ' | '.join(title for title, _ in columns) + ' |', '|' + '---|' * len(columns)]
    for row in rows:
        out.append('| ' + ' | '.join(str(row.get(key) if row.get(key) is not None else '').replace('|', '/')
                                     .replace('\n', ' ') for _, key in columns) + ' |')
    return out + ['']


def render_markdown(summary):
    p = summary['proposal']
    docs = summary['documents']
    req = summary['requirements']
    lines = [f"# Technical Proposal Review and Compliance Summary – {p['quote_ref']}", '',
             f"**{p['title']}** · Client: {p['client']} · Proposal {p['proposal_number']}"
             f"{' · version ' + str(p['version']) if p['version'] else ''}"
             f"{' · submission due ' + p['submission_due'] if p['submission_due'] else ''}", '',
             f"Drafted with: {p['drafted_with']}", '']
    if summary['folder_note']:
        lines += [f"> Technical Proposal folder: {summary['folder_note']}", '']
    lines += ['## 1. Documents reviewed and updated', ''] + _table(docs['updated'], [('Document', 'path'), ('Note', 'note')])
    lines += ['## 2. Documents retained without changes', ''] + _table(docs['retained'], [('Document', 'path')])
    lines += ['## 3. Documents identified as not applicable', ''] + _table(docs['not_applicable'],
                                                                         [('Document', 'path'), ('Reason', 'note')])
    lines += ['## 4. Documents that could not be updated', ''] + _table(docs['not_updated'],
                                                                     [('Document', 'path'), ('Reason', 'note')])
    lines += ['## 5. RFT and Tender Bulletin requirements incorporated', '',
              f"{req['addressed']} of {req['total']} tender requirements are referenced by a proposal section; "
              f"{req['from_bulletins']} come from Tender Bulletins and {req['amended_by_bulletins']} were amended by one."
              + (' The compliance matrix was capped; not every requirement is listed.' if req['truncated'] else ''), '']
    lines += ['Tender Bulletins applied:', ''] + _table(summary['tender_bulletins'], [('Bulletin', 'authority'), ('File', 'path')])
    lines += ['Requirements replaced by a later bulletin (excluded from the proposal):', ''] + _table(
        summary['superseded_requirements'], [('Clause', 'clause_location'), ('Source', 'source_file'),
                                             ('Replaced by', 'superseded_by'), ('Text', 'requirement_text')])
    lines += ['Requirements to be confirmed:', ''] + _table(req['to_be_confirmed'],
                                                            [('Requirement', 'requirement_id'), ('Document', 'authority')])
    lines += ['## 6. Tender figures used in the method statement', ''] + _table(
        summary['figures'], [('Figure', 'caption'), ('Tender file', 'source'), ('Page', 'page')])
    lines += ['## 7. Missing information requiring internal input', ''] + _table(
        summary['missing_information'], [('Severity', 'severity'), ('Item', 'message')])
    lines += ['## 8. Unresolved technical clarifications', ''] + _table(
        summary['clarifications'], [('Severity', 'severity'), ('Item', 'message')])
    lines += ['## 9. Deviations, risks and items for management review', ''] + _table(
        summary['risks_and_deviations'], [('Severity', 'severity'), ('Code', 'code'), ('Item', 'message')])
    if summary['blockers']:
        lines += ['## Publication blockers', ''] + [f'- {item}' for item in summary['blockers']] + ['']
    return '\n'.join(lines)
