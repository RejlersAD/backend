"""Tender commercial terms compared with approved company criteria (Opportunity Analysis).

Each term is `within`, `outside` or `unknown` and cites the tender sentence and the approved
criterion version. An outside term is a concern for Sales Manager review, never an automatic
NO-GO: nothing here changes the recommendation. Limit values are confidential and are returned
only to users of the `sales_commercial_criteria` service; the result itself never states them.
"""
import re

from .commercial_terms import TERMS

LABELS = {'contract_type': 'Contract type', 'payment_period': 'Payment terms',
          'delay_penalty_cap': 'Delay penalties', 'retention': 'Retention'}
SILENT = {'contract_type': 'The tender does not state the contract type.',
          'payment_period': 'The tender does not state a payment period in days.',
          'delay_penalty_cap': 'The tender does not state a cap on delay penalties.',
          'retention': 'The tender does not state a retention percentage.'}
SHOWN_ROWS = 5
NOTE = ('Each result cites the tender and the approved criterion. An outside term is a concern for Sales '
        'Manager review, not an automatic NO-GO. Limit values are shown only to users of the Commercial '
        'Criteria service.')


def _tokens(text):
    return set(re.findall(r'[a-z0-9]+(?:&[a-z0-9]+)*', str(text or '').casefold()))


def _accepted(value, accepted_values):
    words = _tokens(value)
    return any(_tokens(accepted) and _tokens(accepted) <= words for accepted in accepted_values)


def compare(term, rows, criterion):
    """(status, reason, outside rows) for one term against one approved criterion row or None."""
    label = LABELS[term].lower()
    if not rows:
        return 'unknown', SILENT[term], []
    if criterion is None:
        return 'unknown', f'No approved commercial criterion for {label} yet.', []
    values = list(dict.fromkeys(row['value'] for row in rows))
    differ = ' The tender states different values; confirm which applies.' if len(values) > 1 else ''
    if term == 'contract_type':
        outside = [row for row in rows if not _accepted(row['value'], criterion.accepted_values or [])]
        if outside:
            named = ', '.join(dict.fromkeys(row['value'] for row in outside))
            return 'outside', f'Tender contract type {named} is not an approved contract type.{differ}', outside
        return 'within', f'Tender contract type {", ".join(values)} is an approved contract type.{differ}', []
    limit = float(criterion.limit_value)
    outside = [row for row in rows if row['number'] is not None and float(row['number']) > limit]
    if outside:
        named = ', '.join(dict.fromkeys(row['value'] for row in outside))
        return 'outside', f'Tender states {named}, above the approved maximum.{differ}', outside
    return 'within', f'Tender states {", ".join(values)}, within the approved maximum.{differ}', []


def commercial_evidence(evaluation, actor):
    from apps.rbac.action_policy import module_action_allowed

    from ..company_commercial_criteria import MODULE, approved_criteria, limit_text

    can_view_limits = module_action_allowed(actor, MODULE, 'read')
    criteria = approved_criteria()
    stated = (evaluation or {}).get('commercial_terms') or {}
    terms = []
    for term in TERMS:
        rows = stated.get(term) or []
        criterion = criteria.get(term)
        status, reason, outside = compare(term, rows, criterion)
        reference = None
        if criterion is not None:
            reference = {'id': str(criterion.pk), 'version': criterion.version,
                         'label': criterion.get_criterion_display(),
                         'approved_by': (criterion.approved_by.get_full_name() or criterion.approved_by.username)
                         if criterion.approved_by else None,
                         'approved_at': criterion.approved_at.isoformat() if criterion.approved_at else None}
            if can_view_limits:
                reference['limit_text'] = limit_text(term, criterion.limit_value, criterion.accepted_values)
        terms.append({'term': term, 'label': LABELS[term], 'status': status, 'reason': reason,
                      'tender': rows[:SHOWN_ROWS], 'outside_values': list(dict.fromkeys(row['value'] for row in outside)),
                      'criterion': reference})
    counts = {name: sum(row['status'] == name for row in terms) for name in ('within', 'outside', 'unknown')}
    return {'terms': terms, 'counts': counts, 'can_view_limits': can_view_limits, 'note': NOTE}
