"""PO value, budget saving and PR-to-PO cycle time for the procurement dashboard.

Every figure comes from a recorded document. An order whose budget, approval or
issue date is missing is counted as not comparable or not measurable, so a gap
in the records never looks like a saving or a met target.
"""

from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal

from django.db.models import Count
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.invoice_tracker.services.finance_engine import FINANCE_RULES
from apps.payroll.models import PublicHoliday
from apps.procurement.models import PurchaseOrder
from .procurement_vat import decimal_amount
from .requisition_budget import AED, requisition_budget
from .vendor_transmission import TRANSMISSION_KEY


# Public holidays that close the Abu Dhabi office.
HOLIDAY_REGIONS = ('AE-AZ', 'AE', 'COMPANY')
CYCLE_TARGET_DAYS = 10
CYCLE_TARGET_PERCENT = 90
UNLINKED = 'No project linked'
NO_SERVICE = 'No product or service recorded'
# ICV score ranges, as filters on the supplier. Every score falls in exactly one range.
ICV_BANDS = {
    '75-100': {'icv_percentage__gte': 75},
    '50-75': {'icv_percentage__gte': 50, 'icv_percentage__lt': 75},
    '25-50': {'icv_percentage__gte': 25, 'icv_percentage__lt': 50},
    '0-25': {'icv_percentage__lt': 25},
    'none': {'icv_percentage__isnull': True},
}


def _money(value):
    return str(value.quantize(Decimal('0.01'))) if value is not None else None


def _percent(part, whole):
    return round(float(part / whole * 100), 1) if whole else None


def _local_date(value):
    if isinstance(value, datetime):
        return (timezone.localtime(value) if timezone.is_aware(value) else value).date()
    return value


def issue_date(order):
    """First accepted delivery to the vendor, else the recorded PO approval date.

    ``po_date`` is not used: it can be the day the draft was created.
    """
    contacts = order.contact_persons if isinstance(order.contact_persons, dict) else {}
    attempts = contacts.get(TRANSMISSION_KEY)
    sent = [
        parse_datetime(str(row.get('smtp_accepted_at') or ''))
        for row in (attempts if isinstance(attempts, list) else []) if isinstance(row, dict)
    ]
    sent = [_local_date(value) for value in sent if value]
    # An imported PO keeps its signed date here; approved_at is then the import time.
    return min(sent) if sent else order.approved_date or _local_date(order.approved_at)


def working_days(start, end, holidays):
    """Monday to Friday, without public holidays, after ``start`` up to ``end``."""
    weeks, rest = divmod((end - start).days, 7)
    days = weeks * 5 + sum((start + timedelta(days=offset)).weekday() < 5 for offset in range(1, rest + 1))
    return days - sum(start < day <= end and day.weekday() < 5 for day in holidays)


def _budget(order, shared):
    """The linked PR's AED budget, when this order is the only one drawing on it."""
    pr = order.pr_reference
    if pr is None or pr.pk in shared:
        return None
    amount, currency = requisition_budget(pr)
    amount = decimal_amount(amount) if currency == AED else None
    return amount if amount and amount > 0 else None


def _aed_value(order):
    rate = FINANCE_RULES['fx_to_aed'].get((order.currency or 'UNSPECIFIED').upper())
    return Decimal(str(order.total_amount or 0)) * rate if rate is not None else None


def _rows(orders):
    pr_ids = {order.pr_reference_id for order in orders if order.pr_reference_id}
    shared = set(
        PurchaseOrder.objects.filter(pr_reference__in=pr_ids).exclude(status='cancelled').order_by()
        .values('pr_reference').annotate(orders=Count('id')).filter(orders__gt=1)
        .values_list('pr_reference', flat=True)
    )
    holidays = set(PublicHoliday.objects.filter(is_active=True, region__in=HOLIDAY_REGIONS).values_list('date', flat=True))
    rows = []
    for order in orders:
        value = _aed_value(order)
        budget = _budget(order, shared)
        saving = budget - value if budget is not None and value is not None else None
        issued = issue_date(order)
        approved = _local_date(order.pr_reference.approved_at) if order.pr_reference else None
        cycle = working_days(approved, issued, holidays) if approved and issued and issued >= approved else None
        rows.append({
            'order': order, 'value': value, 'budget': budget, 'saving': saving,
            'approved': approved, 'issued': issued, 'cycle': cycle,
            'within': None if cycle is None else cycle <= CYCLE_TARGET_DAYS,
        })
    return rows


def _savings(rows):
    comparable = [row for row in rows if row['saving'] is not None]
    budget = sum((row['budget'] for row in comparable), Decimal('0'))
    saving = sum((row['saving'] for row in comparable), Decimal('0'))
    return {
        'budget': _money(budget) if comparable else None,
        'amount': _money(saving) if comparable else None,
        'percent': _percent(saving, budget) if comparable else None,
        'comparable_orders': len(comparable),
    }


def _compliance(rows):
    measured = [row for row in rows if row['cycle'] is not None]
    within = sum(row['within'] for row in measured)
    percent = _percent(Decimal(within), Decimal(len(measured)))
    return {
        'target_days': CYCLE_TARGET_DAYS, 'target_percent': CYCLE_TARGET_PERCENT,
        'measured_orders': len(measured), 'within_target': within, 'exceeded_target': len(measured) - within,
        'unmeasured_orders': len(rows) - len(measured), 'percent': percent,
        'meets_target': None if percent is None else within * 100 >= CYCLE_TARGET_PERCENT * len(measured),
    }


def _total(rows):
    values = [row['value'] for row in rows]
    return None if None in values else sum(values, Decimal('0'))


def _grouped(rows, fields, identify):
    """Value per group, largest first, with each group's share of the total."""
    groups = defaultdict(list)
    for row in rows:
        groups[identify(row['order'])].append(row)
    total = _total(rows)
    result = [
        {**dict(zip(fields, key)), 'order_count': len(group), 'amount': _total(group)}
        for key, group in groups.items()
    ]
    result.sort(key=lambda row: (row['amount'] is None, -(row['amount'] or 0), row[fields[1]].lower()))
    return [
        {**row, 'amount': _money(row['amount']), 'percent': _percent(row['amount'], total) if total and row['amount'] is not None else None}
        for row in result
    ]


def _by_project(rows):
    def identify(order):
        project = order.enterprise_project
        return (str(project.pk), project.code, project.name) if project else (None, UNLINKED, None)
    return _grouped(rows, ('project_id', 'project', 'name'), identify)


def _by_supplier(rows):
    return _grouped(rows, ('supplier_id', 'supplier'), lambda order: (str(order.vendor_id), order.vendor.name))


def _by_service(rows):
    """By the Product/Service text of the linked requisition; capitals and spacing do not split a group."""
    names = {}

    def identify(order):
        name = ' '.join((order.pr_reference.product_service or '').split()) if order.pr_reference else ''
        return (name.casefold(), names.setdefault(name.casefold(), name)) if name else (None, NO_SERVICE)
    return _grouped(rows, ('service_id', 'service'), identify)


def _may_open(access, *kinds):
    return access is None or any(access.get(kind) for kind in kinds)


def _values(rows, access):
    # Supplier names and requisition texts go only to people who may open those records.
    return {
        'projects': _by_project(rows),
        'suppliers': _by_supplier(rows) if _may_open(access, 'suppliers') else [],
        'services': _by_service(rows) if _may_open(access, 'requisitions', 'orders') else [],
    }


def issued_values(issued_orders, access=None):
    """Issued PO value per project, supplier and service for any set of orders."""
    orders = issued_orders.select_related(None).select_related('enterprise_project', 'vendor', 'pr_reference').only(
        'currency', 'total_amount', 'enterprise_project__code', 'enterprise_project__name',
        'vendor__name', 'pr_reference__product_service').order_by('-po_date', 'po_number')
    return _values([{'order': order, 'value': _aed_value(order)} for order in orders], access)


def _by_month(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row['order'].po_date.strftime('%Y-%m')].append(row)
    return [
        {
            'month': month, 'order_count': len(group), 'amount': _money(_total(group)),
            'savings': _savings(group), 'compliance': _compliance(group),
        }
        for month, group in sorted(groups.items())
    ]


def _icv(vendor, today):
    score, expiry = vendor.icv_percentage, vendor.icv_expiry_date
    recorded = score is not None or vendor.icv_certificate or expiry
    return {
        'icv_percent': str(score) if score is not None else None,
        'icv_expiry': expiry.isoformat() if expiry else None,
        'icv_status': 'Not recorded' if not recorded else 'Expiry not recorded' if not expiry else 'Expired' if expiry < today else 'Valid',
    }


def _icv_summary(rows):
    scores = [row['order'].vendor.icv_percentage for row in rows if row['order'].vendor.icv_percentage is not None]
    return {'average': round(float(sum(scores) / len(scores)), 1) if scores else None, 'scored_orders': len(scores)}


def _order_row(row, today):
    order = row['order']
    return {
        'id': str(order.pk), 'record': order.po_number, 'title': order.title,
        'project': order.enterprise_project.code if order.enterprise_project else None,
        'supplier': order.vendor.name, 'status': order.get_status_display(), 'po_date': order.po_date.isoformat(),
        'requisition': order.pr_reference.pr_number if order.pr_reference else None,
        'value': _money(row['value']), 'budget': _money(row['budget']), 'saving': _money(row['saving']),
        'requisition_approved_on': row['approved'].isoformat() if row['approved'] else None,
        'issued_on': row['issued'].isoformat() if row['issued'] else None,
        'cycle_days': row['cycle'], 'within_target': row['within'], **_icv(order.vendor, today),
        'href': f'/procurement/orders/{order.pk}',
    }


def build_order_analysis(issued_orders, today, access=None):
    """Analyse issued orders; named rows only go to people who may open them."""
    orders = list(
        issued_orders.select_related('pr_reference', 'vendor', 'enterprise_project')
        .defer('approval_signature', 'approval_stamp', 'approval_log', 'items', 'attachments')
        .order_by('-po_date', 'po_number')
    )
    rows = _rows(orders)
    values, vendors = _values(rows, access), {str(order.vendor_id): order.vendor for order in orders}
    return {
        'order_count': len(rows), 'amount': _money(_total(rows)),
        'savings': _savings(rows), 'compliance': _compliance(rows), 'icv': _icv_summary(rows),
        **values, 'months': _by_month(rows),
        'orders': [_order_row(row, today) for row in rows] if _may_open(access, 'orders') else [],
        'suppliers': [{**row, **_icv(vendors[row['supplier_id']], today)} for row in values['suppliers']],
    }
