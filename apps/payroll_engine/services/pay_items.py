"""Keep queued adjustments and their payslip lines in step.

An adjustment becomes a payslip line when a run is generated. There is no
database link between the two, so they are paired here on their contents.
"""
from __future__ import annotations

from django.db.models import Q

from .. import catalog
from ..models import PayrollAdjustment, PayslipLineItem

# Component codes services.excel_import gives to the Other Pay / Deduction columns.
EXCEL_COMPONENT_CODES = ('other_earning', 'leave_payout', 'other_deduction')


def excel_adjustments():
    """Adjustments created by an Excel import: the only ones saved without an author."""
    return PayrollAdjustment.objects.filter(
        created_by__isnull=True, ot_conversion__isnull=True,
        component_code__in=EXCEL_COMPONENT_CODES,
    )


def line_source(adjustment) -> str:
    is_excel = (adjustment.created_by_id is None
                and adjustment.component_code in EXCEL_COMPONENT_CODES
                and not hasattr(adjustment, 'ot_conversion'))
    return catalog.LineItemSource.EXCEL if is_excel else catalog.LineItemSource.ADJUSTMENT


def pair_with_lines(adjustments, lines) -> dict:
    """Return {adjustment.pk: line}. A line edited on the payslip still pairs."""
    adjustments = list(adjustments)
    free = [line for line in lines
            if line.source in (catalog.LineItemSource.ADJUSTMENT, catalog.LineItemSource.EXCEL)
            and line.component_code != catalog.BULK_DEDUCTION_COMPONENT_CODE]
    pairs = {}
    for fields in (('kind', 'component_code', 'label', 'description', 'amount'),
                   ('kind', 'component_code', 'label', 'description'),
                   ('kind', 'component_code')):
        for adj in adjustments:
            if adj.pk in pairs:
                continue
            match = next((line for line in free
                          if all(getattr(line, f) == getattr(adj, f) for f in fields)), None)
            if match is not None:
                pairs[adj.pk] = match
                free.remove(match)
    return pairs


def release_adjustments(payslips) -> int:
    """Return the adjustments on payslips about to be deleted to the waiting list.

    They keep the amount last shown on the payslip. One whose line HR removed is
    cancelled, so it cannot come back unnoticed. Overtime always returns with the
    amount that was approved.
    """
    released = 0
    for slip in payslips:
        applied = list(slip.applied_adjustments.select_related('ot_conversion'))
        if not applied:
            continue
        pairs = pair_with_lines(applied, slip.line_items.all())
        for adj in applied:
            line = pairs.get(adj.pk)
            if hasattr(adj, 'ot_conversion'):
                adj.status = catalog.AdjustmentStatus.PENDING
            elif line is None:
                adj.status = catalog.AdjustmentStatus.CANCELLED
            else:
                adj.status = catalog.AdjustmentStatus.PENDING
                adj.amount = line.amount
            released += adj.status == catalog.AdjustmentStatus.PENDING
            adj.applied_to = None
            adj.applied_at = None
            adj.save(update_fields=['status', 'amount', 'applied_to', 'applied_at', 'updated_at'])
    return released


def hand_entered_lines(**payslip_filter):
    """Lines that exist only on the payslip: typed in by hand, or a bulk deduction."""
    return PayslipLineItem.objects.filter(
        Q(source=catalog.LineItemSource.MANUAL)
        | Q(component_code=catalog.BULK_DEDUCTION_COMPONENT_CODE),
        **payslip_filter,
    )
