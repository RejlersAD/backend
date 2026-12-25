"""Tender inputs of the kick-off meeting from the proposal's own tender analysis (no AI).

The proposal's tender analysis (the one the Technical Proposal build reuses) holds source-linked
fields, the requirement matrix, client questions and the read tender text. The kick-off meeting
reads it when the opportunity's proposal has one; nothing here writes to it.
"""
from __future__ import annotations

import re

MAX_NARRATIVE_BLOCKS = 4
WHOLE_DOCUMENT = 10 ** 6   # last page of a range that covers a whole document
_PAGE = re.compile(r'\b(?:p(?:age)?\.?\s*)(\d{1,4})\b', re.I)


def latest_tender_job(quote):
    """The proposal's latest succeeded tender analysis job, or None."""
    from .models import ProposalBuildJob
    from .tender_analysis import ANALYSIS_MODE

    if quote is None:
        return None
    return (ProposalBuildJob.objects.filter(quote=quote, summary__mode=ANALYSIS_MODE, status='succeeded')
            .order_by('-created_at').first())


def _page(item):
    match = _PAGE.search(str(item.get('location') or ''))
    return int(match.group(1)) if match else None


def _scope_items(items, ranges):
    """Pool items that lie on the pages the analysis marks as the scope of work of their document."""
    kept = []
    for item in items:
        source = str(item.get('source_path') or item.get('source') or '').replace('\\', '/')
        page = _page(item)
        for name, start, end in ranges:
            name = str(name or '').replace('\\', '/')
            # An item without a page belongs to the scope only when the whole document is scope.
            whole = (start, end) == (0, WHOLE_DOCUMENT)
            if (source and name and (source.endswith(name) or name.endswith(source))
                    and (start <= page <= end if page is not None else whole)):
                kept.append(item)
                break
    return kept


def _narratives(summary):
    """Background and objectives clauses of each scope document: [{'heading', 'blocks', 'refs'}].

    Read only from the pages of the scope-of-work parts, so definitions, contract terms and forms
    never appear as the project background.
    """
    from .deterministic_authoring import _clause_narrative, _documents
    from .proposal_engine_service import config
    from .technical_proposal_authoring import excerpt_pool

    from .kom_outline import scope_pages

    analysis = summary.get('analysis') or {}
    # A scope document whose other parts are only general text is read whole (its introduction and
    # background often sit in the 'general' pages); otherwise only its scope pages.
    ranges = [(name, start, end) for name, pages in scope_pages(analysis).items()
              for start, end in (pages if pages is not None else [(0, WHOLE_DOCUMENT)])]
    if not ranges or not summary.get('read_sources'):
        return []
    pool = excerpt_pool(summary.get('catalogued_requirements') or [], summary['read_sources'],
                        config()['author']['max_excerpt_chars'])
    by_id = {item['id']: item for item in pool}
    result = []
    for path, items in _documents(pool).items():
        scoped = _scope_items(items, ranges)
        if not scoped:
            continue
        used = set()
        for heading in ('Project background', 'Project objectives'):
            blocks = _clause_narrative(scoped, heading, used)[:MAX_NARRATIVE_BLOCKS]
            if not blocks:
                continue
            refs, cited = [], []
            for block in blocks:
                # Each block keeps its own sources, so a fact is cited where it was read.
                block_refs = [{'source_file': (by_id.get(ref) or {}).get('source') or path,
                               'source_page': (by_id.get(ref) or {}).get('location') or ''}
                              for ref in block.get('citations') or []]
                refs += block_refs
                cited.append({'text': block.get('text') or '', 'items': list(block.get('items') or []),
                              'sources': block_refs})
            result.append({'heading': heading, 'document': path, 'blocks': cited,
                           'source': refs[0] if refs else {'source_file': path, 'source_page': ''}})
    return result


def proposal_tender(quote):
    """{'job_id', 'updated_at', 'analysis', 'disciplines', 'narratives', 'outline', 'work_types'} of the
    proposal, or None. 'outline': the scope documents' numbered sections (kom_outline.build_outline)."""
    from .kom_outline import build_outline
    from .tailored_authoring import work_types

    job = latest_tender_job(quote)
    summary = (job.summary or {}) if job else {}
    if not summary.get('analysis'):
        return None
    disciplines = {row.get('id'): list(row.get('disciplines') or [])
                   for row in summary.get('catalogued_requirements') or [] if row.get('id')}
    return {'job_id': str(job.pk), 'updated_at': job.updated_at.isoformat(), 'analysis': summary['analysis'],
            'disciplines': disciplines, 'narratives': _narratives(summary), 'outline': build_outline(summary),
            'work_types': sorted(work_types(summary['analysis']))}
