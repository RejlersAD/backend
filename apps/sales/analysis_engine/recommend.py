"""Phase 6: next steps and clarification questions, each from a named rule with its sources.

Every step comes from a finding the engine made (a field, a clause, a scorecard input) and
carries that finding's source references or the rule that raised it. Nothing here reads
tender text; it only combines findings that are already sourced.
"""
FIELD_LABELS = {
    'clarification_deadline': 'deadline for clarification questions',
    'site_visit': 'site visit or pre-bid meeting date',
    'submission_deadline': 'submission deadline',
    'award_date': 'expected award date',
    'start_date': 'expected start date',
}
# Clause categories that need commercial or legal review before a bid decision.
REVIEW_CATEGORIES = {
    'liability': 'liability and indemnity',
    'liquidated_damages': 'liquidated damages',
    'bonds_guarantees': 'bonds and guarantees',
    'insurance': 'insurance',
    'warranty': 'warranty and defects liability',
    'termination': 'termination and suspension',
    'payment': 'payment terms',
    'law_disputes': 'governing law and disputes',
}
SOURCES_KEPT = 5


def _step(kind, rule_id, text, sources=(), sources_total=None, **extra):
    sources = list(sources)
    return {'kind': kind, 'rule_id': rule_id, 'text': text, 'sources': sources[:SOURCES_KEPT],
            'sources_total': len(sources) if sources_total is None else sources_total, **extra}


def build_next_steps(fields, scorecard, clauses):
    """Ordered next steps. `fields`: engine field summaries; `scorecard`: build_scorecard output;
    `clauses`: {category: {'sources': [...], 'total': n}} for clauses found in tender documents."""
    steps = []
    for field, label in FIELD_LABELS.items():
        summary = fields.get(field)
        if summary is None:
            if field == 'submission_deadline':
                steps.append(_step('clarification', 'next.field_not_found',
                                   f'No {label} was found in the tender documents: confirm it with the client.',
                                   field=field))
            continue
        sources = [item['source'] for item in summary.get('candidates', [])]
        total = summary.get('candidates_total', len(sources))
        if summary['status'] == 'conflict':
            values = ', '.join(' '.join(filter(None, (value['date'], value['time']))) for value in summary['values'][:6])
            steps.append(_step('clarification', 'next.field_values_differ',
                               f'The documents give different values for the {label} ({values}): ask the client '
                               f'which one applies.', sources, total, field=field))
        elif any(item.get('day_first_assumed') for item in summary.get('candidates', [])):
            selected = summary['selected']
            steps.append(_step('clarification', 'next.date_order_assumed',
                               f'The {label} was read as {selected["date"]} assuming day before month: '
                               f'confirm the date with the client.', sources, total, field=field))
    for category, label in REVIEW_CATEGORIES.items():
        found = clauses.get(category)
        if found:
            steps.append(_step('review', 'next.review_clause_category',
                               f'Commercial and legal review of the {label} clauses '
                               f'({found["total"]} found).', found['sources'], found['total'], category=category))
    for item in scorecard.get('missing_inputs', []):
        steps.append(_step('internal', 'next.confirm_internal_input', item))
    return steps
