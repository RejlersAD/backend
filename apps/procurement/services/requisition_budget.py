"""The purchase requisition budget is always in AED, whatever the PR currency.

``price_remarks_data.budget_in_aed`` holds a budget known to be AED. Records
saved before this rule can hold a budget in another PR currency without that
value. They keep their recorded currency until a person enters an AED budget:
nothing here converts or relabels them.
"""

from .procurement_vat import decimal_amount

AED = 'AED'
BUDGET_IN_AED = 'budget_in_aed'
RECORDED_CURRENCY = 'budget_recorded_currency'


def _code(value):
    return str(value or AED).strip().upper()


def budget_with_currency(budget, currency, metadata):
    """Return the recorded budget and the currency it is really in."""
    metadata = metadata if isinstance(metadata, dict) else {}
    if metadata.get(BUDGET_IN_AED) not in (None, ''):
        return metadata[BUDGET_IN_AED], AED
    return budget, _code(metadata.get(RECORDED_CURRENCY) or currency)


def requisition_budget(pr):
    return budget_with_currency(
        getattr(pr, 'estimated_budget', None), getattr(pr, 'currency', None),
        getattr(pr, 'price_remarks_data', None),
    )


def price_or_budget(price, currency, budget, metadata):
    """Use the price in its own currency, or an unpriced PR's budget in AED."""
    if not price and decimal_amount(budget):
        return budget, budget_with_currency(budget, currency, metadata)[1]
    return price, currency


def keep_budget_currency(metadata, pr):
    """Retain the meaning of a saved budget when only the PR currency changes."""
    amount, currency = requisition_budget(pr)
    if amount in (None, ''):
        return
    if currency == AED:
        metadata[BUDGET_IN_AED] = str(amount)
        metadata.pop(RECORDED_CURRENCY, None)
    else:
        metadata.pop(BUDGET_IN_AED, None)
        metadata[RECORDED_CURRENCY] = currency


def apply_budget_currency(values, instance=None):
    """Record an entered budget as AED before a create or update is saved."""
    saved = (getattr(instance, 'price_remarks_data', None) or {}) if instance else {}
    metadata = dict(values.get('price_remarks_data', saved) or {})
    original = dict(metadata)
    previous = instance.estimated_budget if instance else None
    budget = values.get('estimated_budget', previous)
    was_unconfirmed = bool(instance) and previous is not None and requisition_budget(instance)[1] != AED
    entered_aed = metadata.get(BUDGET_IN_AED) not in (None, '')

    if budget is None:
        if previous is not None:
            metadata.pop(BUDGET_IN_AED, None)
        metadata.pop(RECORDED_CURRENCY, None)
    elif budget != previous:
        if (was_unconfirmed and not entered_aed and 'price_remarks_data' in values
                and metadata.get(RECORDED_CURRENCY)):
            # Removing a line only reduces the old-currency total; no AED
            # amount was entered.
            metadata[RECORDED_CURRENCY] = requisition_budget(instance)[1]
        else:
            metadata[BUDGET_IN_AED] = str(budget)
            metadata.pop(RECORDED_CURRENCY, None)
    elif entered_aed:
        metadata.pop(RECORDED_CURRENCY, None)
    elif (
        saved.get(BUDGET_IN_AED) not in (None, '') or saved.get(RECORDED_CURRENCY)
        or _code(values.get('currency', instance.currency)) != _code(instance.currency)
    ):
        keep_budget_currency(metadata, instance)

    if metadata != original or 'price_remarks_data' in values:
        values['price_remarks_data'] = metadata
