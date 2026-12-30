"""Governed procurement command-centre calculations.

All dashboard values are produced here so the UI never invents financial,
workflow, risk, or performance measures.
"""

from calendar import monthrange
from collections import defaultdict
from datetime import date, datetime, time, timezone as dt_timezone
from decimal import Decimal
from statistics import median

from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.db.models.functions import TruncMonth, TruncYear
from django.utils import timezone
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework.exceptions import ValidationError as WorkflowValidationError

from apps.core.project_models import Project as EnterpriseProject
from apps.procurement.models import (
    ProcurementCalculationAudit,
    ProcurementReportingSnapshot,
    PurchaseOrder,
    PurchaseRequisition,
    Receipt,
    Vendor,
)
from apps.procurement.services.purchase_order_approvals import _entry_matches_user, can_approve as can_approve_order
from apps.procurement.services.requisition_workflow import RequisitionWorkflowService
from apps.invoice_tracker.services.finance_engine import FINANCE_RULES
from .purchase_order_analysis import ICV_BANDS, build_order_analysis, issued_values
from .requisition_budget import price_or_budget
from .requisition_status import canonicalize_pr_status


DEFINITION_VERSION = '2026.6'
REPORTING_CURRENCY = 'AED'
VENDOR_REQUIRED_FIELDS = (
    ('tax_id', 'Tax information'),
    ('trade_license_number', 'Trade licence'),
    ('contact_person', 'Contact person'),
    ('email', 'Email'),
    ('phone', 'Phone'),
    ('address', 'Address'),
    ('country', 'Country'),
)
TERMINOLOGY = {
    'approved_requisition_value': 'Value of approved or PO-converted purchase requisitions in their transaction currency.',
    'po_commitment': 'Gross value of issued, acknowledged, in-progress, partially received or completed purchase orders; drafts are excluded.',
    'po_commitment_aed': 'PO commitments converted to AED using the controlled Finance FX-to-AED rate table; the total is unavailable if any source currency has no configured rate.',
    'invoiced_value': 'Value of PO-linked invoices with a Verified match status, grouped by invoice currency.',
    'received_value': 'Unavailable until receipt lines carry governed accepted quantity and unit-value data.',
    'paid_value': 'Paid amount on PO-linked Finance invoices recorded as Partially Paid or Paid, grouped by currency and payment date.',
    'realized_savings': 'Unavailable until Procurement and Finance approve a baseline-based savings register.',
    'budget_savings': 'AED budget on the linked purchase requisition minus the gross value of its issued PO. Orders without an AED budget, or sharing one requisition with another order, are left out. This is not a Finance-approved realized saving.',
    'pr_to_po_cycle': 'Working days (Monday to Friday, without public holidays) from requisition approval until the PO was first sent to the vendor, or was approved when no sending is recorded. The target is at least 90% within 10 days.',
    'icv_score': 'In-Country Value percentage recorded for the supplier in Vendors. The average counts each issued PO whose supplier has a score, with equal weight. An expired certificate keeps its recorded score.',
    'po_value_by_service': 'Issued PO value grouped by the Product/Service text of the linked purchase requisition. Texts that differ only in capitals or spacing count as one; other differences stay separate.',
    'overdue_requisition': 'Submitted or in-review requisition whose review deadline or required date is before today.',
    'overdue_delivery': 'Non-completed, non-cancelled purchase order whose expected delivery date is before today.',
    'pending_inspection': 'Goods receipt with Pending Inspection status.',
    'on_time_delivery': 'Completed orders with actual delivery on or before expected delivery, divided by completed orders having both dates.',
    'needs_action': 'Open procurement work. An approval is marked as yours only while your own approval step can be decided.',
    'supplier_watch': 'Factual supplier master-data and compliance exceptions; this is not a predictive risk score.',
}


def _decimal(value):
    return Decimal(str(value or 0))


def _money_rows(queryset, amount_field, currency_field='currency'):
    rows = queryset.values(currency_field).annotate(amount=Sum(amount_field)).order_by(currency_field)
    return [
        {'currency': (row[currency_field] or 'UNSPECIFIED').upper(), 'amount': str(_decimal(row['amount']).quantize(Decimal('0.01')))}
        for row in rows
    ]


def _to_aed(rows):
    """Convert grouped transaction-currency rows with the Finance rule book."""
    rates = FINANCE_RULES['fx_to_aed']
    total = Decimal('0')
    conversions = []
    missing = []
    for row in rows:
        currency = (row.get('currency') or 'UNSPECIFIED').upper()
        amount = _decimal(row.get('amount'))
        rate = rates.get(currency)
        if rate is None:
            missing.append(currency)
            conversions.append({'currency': currency, 'amount': str(amount), 'rate': None, 'amount_aed': None})
            continue
        amount_aed = amount * rate
        total += amount_aed
        conversions.append({
            'currency': currency,
            'amount': str(amount),
            'rate': str(rate),
            'amount_aed': str(amount_aed.quantize(Decimal('0.01'))),
        })
    complete = not missing
    return {
        'currency': REPORTING_CURRENCY,
        'amount': str(total.quantize(Decimal('0.01'))) if complete else None,
        'conversion_complete': complete,
        'missing_currencies': sorted(set(missing)),
        'conversions': conversions,
        'rate_source': 'Finance controlled configuration (FINANCE_RULES.fx_to_aed)',
        'definition_version': DEFINITION_VERSION,
    }


def _requisition_value_rows(queryset):
    grouped = defaultdict(Decimal)
    for row in queryset.values('currency', 'net_total_excl_vat', 'total_price', 'estimated_budget', 'price_remarks_data'):
        amount, currency = price_or_budget(
            row['net_total_excl_vat'] or row['total_price'], row['currency'],
            row['estimated_budget'], row['price_remarks_data'],
        )
        grouped[(currency or 'UNSPECIFIED').upper()] += _decimal(amount)
    return [{'currency': currency, 'amount': str(grouped[currency])} for currency in sorted(grouped)]


def _iso(value):
    return value.isoformat() if value else None


def _day_start(value):
    return timezone.make_aware(datetime.combine(value, time.min), dt_timezone.utc)


def _day_end(value):
    return timezone.make_aware(datetime.combine(value, time.max), dt_timezone.utc)


def _user_department(user):
    employee = getattr(user, 'employee_master', None)
    return (getattr(employee, 'department', '') or '').strip()


def _parse_date(value, field):
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f'{field} must use YYYY-MM-DD format.') from exc


def _scope_querysets(user, params):
    scope_type = (params.get('scope') or 'portfolio').strip().lower()
    if scope_type not in {'portfolio', 'my_projects', 'department', 'project'}:
        raise ValueError('scope must be portfolio, my_projects, department, or project.')

    project_id = (params.get('project') or '').strip()
    department = (params.get('department') or '').strip()
    currency = (params.get('currency') or '').strip().upper()
    period_start = _parse_date(params.get('period_start'), 'period_start')
    period_end = _parse_date(params.get('period_end'), 'period_end')
    if period_start and period_end and period_start > period_end:
        raise ValueError('period_start cannot be later than period_end.')

    projects = EnterpriseProject.objects.all()
    prs = PurchaseRequisition.objects.select_related('enterprise_project', 'vendor')
    pos = PurchaseOrder.objects.select_related('enterprise_project', 'vendor', 'created_by')

    if scope_type == 'my_projects':
        projects = projects.filter(Q(owner=user) | Q(team_members=user)).distinct()
        prs = prs.filter(enterprise_project__in=projects)
        pos = pos.filter(enterprise_project__in=projects)
    elif scope_type == 'project':
        if not project_id:
            raise ValueError('project is required when scope=project.')
        projects = projects.filter(pk=project_id)
        if not projects.exists():
            raise ValueError('The selected enterprise project does not exist.')
        prs = prs.filter(enterprise_project_id=project_id)
        pos = pos.filter(enterprise_project_id=project_id)
    elif scope_type == 'department':
        department = department or _user_department(user)
        if not department:
            raise ValueError('department is required because the user has no assigned department.')
        prs = prs.filter(department__iexact=department)
        pos = pos.filter(
            Q(pr_reference__department__iexact=department)
            | Q(enterprise_project__in=projects.filter(custom_fields__department__iexact=department))
        ).distinct()

    if currency:
        prs = prs.filter(currency__iexact=currency)
        pos = pos.filter(currency__iexact=currency)

    orders_in_scope = pos
    receipts = Receipt.objects.select_related(
        'purchase_order', 'purchase_order__enterprise_project', 'purchase_order__vendor'
    ).filter(purchase_order__in=orders_in_scope)
    from apps.finance.models import Invoice
    invoices = Invoice.objects.select_related('vendor').filter(purchase_orders__in=orders_in_scope).distinct()
    if currency:
        invoices = invoices.filter(currency__iexact=currency)
    paid_invoices = invoices.filter(payment_status__in=['partial', 'paid'], paid_amount__gt=0)
    # Apply the period to each document's own accounting/operational date.
    # A receipt in the period must not disappear merely because its PO was
    # raised in an earlier period.
    if period_start:
        prs = prs.filter(created_at__gte=_day_start(period_start))
        pos = pos.filter(po_date__gte=period_start)
        receipts = receipts.filter(receipt_date__gte=period_start)
        invoices = invoices.filter(invoice_date__gte=period_start)
        paid_invoices = paid_invoices.filter(payment_date__gte=period_start)
    if period_end:
        prs = prs.filter(created_at__lte=_day_end(period_end))
        pos = pos.filter(po_date__lte=period_end)
        receipts = receipts.filter(receipt_date__lte=period_end)
        invoices = invoices.filter(invoice_date__lte=period_end)
        paid_invoices = paid_invoices.filter(payment_date__lte=period_end)
    return {
        'scope': {
            'type': scope_type,
            'project_id': project_id or None,
            'department': department or None,
            'period_start': _iso(period_start),
            'period_end': _iso(period_end),
            'currency': currency or None,
        },
        'projects': projects,
        'requisitions': prs,
        'orders': pos,
        'receipts': receipts,
        'invoices': invoices,
        'paid_invoices': paid_invoices,
        'period_start': period_start,
        'period_end': period_end,
    }


def _parse_focus(params):
    """Optional chart selections that narrow a report inside its own scope."""
    month = (params.get('month') or '').strip()
    day = (params.get('day') or '').strip()
    icv = (params.get('icv') or '').strip().lower()
    supplier = (params.get('supplier') or '').strip()
    po_status = (params.get('po_status') or '').strip().lower()
    if month:
        first = _parse_date(f'{month}-01', 'month')
        if first.strftime('%Y-%m') != month:
            raise ValueError('month must use YYYY-MM format.')
    if day and _parse_date(day, 'day').isoformat() != day:
        raise ValueError('day must use YYYY-MM-DD format.')
    if day and month and not day.startswith(month):
        raise ValueError('The selected day is not in the selected month.')
    if icv and icv not in ICV_BANDS:
        raise ValueError('The selected ICV score range does not exist.')
    if po_status and po_status not in dict(PurchaseOrder.STATUS_CHOICES):
        raise ValueError('The selected purchase order status does not exist.')
    supplier_name = None
    if supplier:
        try:
            supplier_name = Vendor.objects.filter(pk=supplier).values_list('name', flat=True).first()
        except (DjangoValidationError, ValueError) as exc:
            raise ValueError('The selected supplier does not exist.') from exc
        if supplier_name is None:
            raise ValueError('The selected supplier does not exist.')
    return {'month': month or None, 'day': day or None, 'icv': icv or None, 'supplier': supplier or None, 'supplier_name': supplier_name, 'po_status': po_status or None}


def _apply_focus(scoped, focus, *, without=None):
    """Narrow every document queryset; a chart skips its own selection.

    A month or a day uses each document's own date, exactly like the reporting period.
    A purchase order status describes orders, so requisitions are unchanged.
    """
    result = dict(scoped)
    month, supplier, po_status, icv = (
        None if key == without else focus[key] for key in ('month', 'supplier', 'po_status', 'icv')
    )
    day = None if without == 'month' else focus['day']
    if day or month:
        first = date.fromisoformat(day or f'{month}-01')
        last = first if day else first.replace(day=monthrange(first.year, first.month)[1])
        result['requisitions'] = result['requisitions'].filter(created_at__gte=_day_start(first), created_at__lte=_day_end(last))
        result['orders'] = result['orders'].filter(po_date__range=(first, last))
        result['receipts'] = result['receipts'].filter(receipt_date__range=(first, last))
        result['invoices'] = result['invoices'].filter(invoice_date__range=(first, last))
        result['paid_invoices'] = result['paid_invoices'].filter(payment_date__range=(first, last))
    order_filter = {}
    if supplier:
        result['requisitions'] = result['requisitions'].filter(vendor_id=supplier)
        order_filter['vendor_id'] = supplier
    if icv:
        score = {f'vendor__{key}': value for key, value in ICV_BANDS[icv].items()}
        result['requisitions'] = result['requisitions'].filter(vendor__isnull=False, **score)
        order_filter.update(score)
    if po_status:
        order_filter['status'] = po_status
    if order_filter:
        result['orders'] = result['orders'].filter(**order_filter)
        result['receipts'] = result['receipts'].filter(**{f'purchase_order__{key}': value for key, value in order_filter.items()})
        matching = PurchaseOrder.objects.filter(**order_filter)
        # A subquery keeps an invoice linked to several orders from being counted twice.
        for key in ('invoices', 'paid_invoices'):
            linked = result[key].model.objects.filter(purchase_orders__in=matching).values('pk')
            result[key] = result[key].filter(pk__in=linked)
    return result


def _commitments(pos):
    return pos.exclude(status__in=['draft', 'cancelled'])


def _document_sets(prs, pos, receipts, today):
    """The one definition of which documents each dashboard number counts."""
    issued = _commitments(pos)
    completed = pos.filter(status='completed')
    return {
        'requisitions': prs,
        'approved_requisitions': prs.filter(status__in=['approved', 'converted']),
        'pending_approvals': prs.filter(status__in=['submitted', 'in_review']),
        'purchase_orders': pos,
        'draft_orders': pos.filter(status='draft'),
        'issued_orders': issued,
        'acknowledged_orders': issued.filter(Q(confirmation_date__isnull=False) | Q(status='acknowledged')),
        'received_orders': issued.filter(receipts__status='accepted').distinct(),
        'completed_orders': completed,
        'measurable_orders': completed.filter(expected_delivery__isnull=False, actual_delivery__isnull=False),
        'overdue_orders': issued.filter(expected_delivery__lt=today).exclude(status='completed'),
        'pending_inspections': receipts.filter(status='pending'),
    }


RECORD_SETS = {
    'requisitions': ('requisitions', 'Requisitions'),
    'approved_requisitions': ('requisitions', 'Approved requisitions'),
    'pending_approvals': ('requisitions', 'Requisitions awaiting a decision'),
    'purchase_orders': ('orders', 'Purchase orders'),
    'draft_orders': ('orders', 'Draft purchase orders'),
    'issued_orders': ('orders', 'Purchase orders in committed spend'),
    'acknowledged_orders': ('orders', 'Orders acknowledged by the supplier'),
    'received_orders': ('orders', 'Orders with an accepted receipt'),
    'completed_orders': ('orders', 'Completed purchase orders'),
    'measurable_orders': ('orders', 'Completed orders with both delivery dates'),
    'overdue_orders': ('orders', 'Overdue deliveries'),
    'pending_inspections': ('receipts', 'Receipts awaiting inspection'),
    'supplier_watch': ('suppliers', 'Supplier records needing attention'),
    'suppliers': ('suppliers', 'Suppliers in this report'),
}
RECORD_MODULES = {
    'requisitions': 'procurement_requisitions',
    'orders': 'procurement_orders',
    'receipts': 'procurement_receipts',
    'suppliers': 'procurement_vendors',
    'invoices': 'finance_incoming',
}
RECORD_LIMIT = 200
ACTION_LIMIT = 100


def _waiting_on(pr):
    """Names on the approval level that may act now, from the decision service."""
    step = pr.current_approval_step
    try:
        _, stages = RequisitionWorkflowService._active_level_stages(pr, RequisitionWorkflowService._workflow(pr))
    except WorkflowValidationError:
        return None
    finally:
        pr.current_approval_step = step
    names = [str(stage.get('user_name') or stage.get('approver') or '').strip() for _, stage in stages]
    return ', '.join(dict.fromkeys(name for name in names if name)) or None


def _order_awaits(order, user):
    # The cheap assignment match avoids the full eligibility check on every order.
    return any(
        isinstance(entry, dict) and _entry_matches_user(entry, user) for entry in (order.approval_log or [])
    ) and can_approve_order(order, user)


ACTION_KINDS = {
    'pr_approval': ('requisitions', 'approvals'),
    'awaiting_approval': ('requisitions', 'approvals'),
    'overdue_requisition': ('requisitions', 'approvals'),
    'po_approval': ('orders', 'approvals'),
    'overdue_delivery': ('orders', 'deliveries'),
    'supplier_acknowledgement': ('orders', 'deliveries'),
    'draft_purchase_order': ('orders', 'drafts'),
    'pending_inspection': ('receipts', 'deliveries'),
    'invoice_match_exception': ('invoices', 'invoices'),
}


def _grouped_actions(actions, today, access):
    """Add the tabs each action belongs to and hide modules the person cannot open."""
    rows = []
    for row in actions:
        kind, group = ACTION_KINDS[row['type']]
        mine = row.get('owner') == 'You'
        if access is not None and not access.get(kind) and not mine:
            continue
        overdue = bool(row.get('due_date') and row['due_date'] < today.isoformat())
        groups = ['all', group, *(['mine'] if mine else []), *(['overdue'] if overdue else [])]
        rows.append({**row, 'kind': kind, 'mine': mine, 'overdue': overdue, 'groups': groups})
    severity_order = {'critical': 0, 'warning': 1, 'info': 2}
    rows.sort(key=lambda row: (not row['mine'], severity_order[row['severity']], -(row['age_days'] or 0)))
    counts = {key: 0 for key in ('all', 'mine', 'overdue', 'approvals', 'drafts', 'deliveries', 'invoices')}
    for row in rows:
        for group in row['groups']:
            counts[group] += 1
    return rows, counts


def _actions(user, prs, pos, receipts, invoices, today):
    actions = []

    for pr in prs.filter(status__in=['submitted', 'in_review']).order_by('review_due_at', 'required_date'):
        due = pr.review_due_at.date() if pr.review_due_at else pr.required_date
        mine = RequisitionWorkflowService.can_approve(pr, user)
        overdue = bool(due and due < today)
        amount, currency = price_or_budget(
            pr.net_total_excl_vat or pr.total_price, pr.currency, pr.estimated_budget, pr.price_remarks_data,
        )
        actions.append({
            'type': 'pr_approval' if mine else 'overdue_requisition' if overdue else 'awaiting_approval',
            'severity': 'critical' if overdue else 'warning' if mine else 'info',
            'record': pr.pr_number,
            'title': pr.title or pr.product_service or 'Purchase requisition',
            'project': pr.enterprise_project.code if pr.enterprise_project else None,
            'supplier': pr.vendor.name if pr.vendor else None,
            'owner': 'You' if mine else _waiting_on(pr),
            'due_date': _iso(due),
            'age_days': max((today - due).days, 0) if due else None,
            'currency': (currency or '').upper(),
            'value': str(_decimal(amount)),
            'href': f'/procurement/requisitions/{pr.id}',
        })

    incomplete = pos.exclude(status__in=['draft', 'completed', 'cancelled'])
    for po in incomplete.order_by('expected_delivery', 'po_date'):
        mine = _order_awaits(po, user)
        overdue = bool(po.expected_delivery and po.expected_delivery < today)
        awaiting_ack = po.status == 'sent' and not po.confirmation_date
        if mine or overdue or awaiting_ack:
            kind = 'po_approval' if mine else ('overdue_delivery' if overdue else 'supplier_acknowledgement')
            due = po.expected_delivery
            actions.append({
                'type': kind,
                'severity': 'critical' if overdue else 'warning',
                'record': po.po_number,
                'title': po.title,
                'project': po.enterprise_project.code if po.enterprise_project else None,
                'supplier': po.vendor.name,
                'owner': 'You' if mine else po.buyer_reference_pe or po.buyer_reference_pm or None,
                'due_date': _iso(due),
                'age_days': max((today - due).days, 0) if due and due < today else (today - po.po_date).days,
                'currency': (po.currency or '').upper(),
                'value': str(_decimal(po.total_amount)),
                'href': f'/procurement/orders/{po.id}',
            })

    for po in pos.filter(status='draft').order_by('po_date'):
        age = max((today - po.po_date).days, 0)
        mine = _order_awaits(po, user)
        actions.append({
            'type': 'po_approval' if mine else 'draft_purchase_order',
            'severity': 'critical' if age > 7 else 'warning',
            'record': po.po_number,
            'title': po.title,
            'project': po.enterprise_project.code if po.enterprise_project else None,
            'supplier': po.vendor.name,
            'owner': 'You' if mine or po.created_by_id == user.id else po.buyer_reference_pe or po.buyer_reference_pm or None,
            'due_date': None,
            'age_days': age,
            'currency': (po.currency or '').upper(),
            'value': str(_decimal(po.total_amount)),
            'href': f'/procurement/orders/{po.id}',
        })

    for receipt in receipts.filter(status='pending').order_by('receipt_date'):
        actions.append({
            'type': 'pending_inspection',
            'severity': 'critical' if (today - receipt.receipt_date).days > 2 else 'warning',
            'record': receipt.receipt_number,
            'title': f'Inspect delivery for {receipt.purchase_order.po_number}',
            'project': receipt.purchase_order.enterprise_project.code if receipt.purchase_order.enterprise_project else None,
            'supplier': receipt.purchase_order.vendor.name,
            'owner': None,
            'due_date': None,
            'age_days': (today - receipt.receipt_date).days,
            'currency': (receipt.purchase_order.currency or '').upper(),
            'value': None,
                'href': f'/procurement/receipts?receipt={receipt.id}',
        })

    for invoice in invoices.filter(match_status='exception').order_by('due_date', 'invoice_date'):
        due = invoice.due_date
        actions.append({
            'type': 'invoice_match_exception',
            'severity': 'critical',
            'record': invoice.invoice_number,
            'title': 'Resolve invoice matching exception',
            'project': None,
            'supplier': invoice.vendor_name or (invoice.vendor.name if invoice.vendor else None),
            'owner': 'Procurement',
            'due_date': _iso(due),
            'age_days': max((today - due).days, 0) if due and due < today else 0,
            'currency': (invoice.currency or '').upper(),
            'value': str(_decimal(invoice.total_amount or invoice.amount)),
            'href': f'/finance/incoming-invoices/{invoice.id}',
        })

    return actions


def _supplier_watch(vendors, today):
    watch = []
    for vendor in vendors:
        issues = []
        if vendor.status != 'active':
            issues.append(('Supplier status is not active', 'high'))
        if str(vendor.audit_status or '').lower() == 'failed':
            issues.append(('Supplier audit failed', 'high'))
        if vendor.icv_expiry_date and vendor.icv_expiry_date < today:
            issues.append(('ICV certificate expired', 'high'))
        missing = [label for field, label in VENDOR_REQUIRED_FIELDS if not getattr(vendor, field, None)]
        if missing:
            issues.append((f'Missing {", ".join(missing[:2])}' + (' and more' if len(missing) > 2 else ''), 'medium'))
        if issues:
            severity = 'high' if any(level == 'high' for _, level in issues) else 'medium'
            watch.append({
                'id': str(vendor.id),
                'supplier': vendor.name,
                'issue': issues[0][0],
                'issues': [text for text, _ in issues],
                'issue_count': len(issues),
                'severity': severity,
                'href': f'/procurement/vendors?vendor={vendor.id}',
            })
    return sorted(watch, key=lambda row: (row['severity'] != 'high', row['supplier'].lower()))


def _supplier_spend(commitments):
    rows = commitments.values('currency', 'vendor__id', 'vendor__name').annotate(
        amount=Sum('total_amount')
    ).order_by('currency', '-amount')
    rates = FINANCE_RULES['fx_to_aed']
    grouped = defaultdict(Decimal)
    missing = set()
    for row in rows:
        currency = (row['currency'] or 'UNSPECIFIED').upper()
        rate = rates.get(currency)
        if rate is None:
            missing.add(currency)
            continue
        key = (str(row['vendor__id']) if row['vendor__id'] else None, row['vendor__name'] or 'Unassigned supplier')
        grouped[key] += _decimal(row['amount']) * rate
    suppliers = [
        {'supplier_id': supplier_id, 'supplier': supplier, 'amount': str(amount.quantize(Decimal('0.01')))}
        for (supplier_id, supplier), amount in sorted(grouped.items(), key=lambda item: item[1], reverse=True)[:5]
    ]
    return [{'currency': REPORTING_CURRENCY, 'suppliers': suppliers, 'missing_currencies': sorted(missing)}]


def _spend_trend(commitments, period_start, period_end, today):
    """Distribute governed commitments by PO month, without inventing forecasts."""
    grouped = defaultdict(list)
    order_counts = defaultdict(int)
    for row in commitments.annotate(month=TruncMonth('po_date')).values('month', 'currency').annotate(
        amount=Sum('total_amount'), order_count=Count('id')
    ).order_by('month', 'currency'):
        month = row['month'].strftime('%Y-%m')
        grouped[month].append({'currency': row['currency'], 'amount': row['amount']})
        order_counts[month] += row['order_count']

    # Unfiltered reports include historical commitments so their trend reconciles
    # to the headline total. The current year still starts with January zeroes.
    first = (period_start or today.replace(month=1, day=1)).replace(day=1)
    last = (period_end or today).replace(day=1)
    if not period_start and grouped:
        first = min(first, date.fromisoformat(f'{min(grouped)}-01'))
    if not period_end and grouped:
        last = max(last, date.fromisoformat(f'{max(grouped)}-01'))
    months = []
    missing = set()
    cumulative = Decimal('0')
    current = first
    while current <= last:
        month = current.strftime('%Y-%m')
        converted = _to_aed(grouped[month])
        missing.update(converted['missing_currencies'])
        if converted['amount'] is not None:
            cumulative += sum(
                (_decimal(row['amount']) * FINANCE_RULES['fx_to_aed'][(row['currency'] or 'UNSPECIFIED').upper()]
                 for row in grouped[month]),
                Decimal('0'),
            )
        months.append({
            'month': month,
            'amount': converted['amount'],
            'cumulative_amount': str(cumulative.quantize(Decimal('0.01'))) if not missing else None,
            'order_count': order_counts[month],
            'missing_currencies': converted['missing_currencies'],
        })
        if current.year == 9999 and current.month == 12:
            break
        current = date(current.year + (current.month == 12), current.month % 12 + 1, 1)
    return {
        'currency': REPORTING_CURRENCY,
        'months': months,
        'conversion_complete': not missing,
        'missing_currencies': sorted(missing),
        'date_basis': 'Purchase order date',
    }


def _issued_periods(commitments, trunc, key, style):
    """Issued POs per PO date or year; periods without an order are left out."""
    grouped, counts = defaultdict(list), defaultdict(int)
    for row in commitments.annotate(bucket=trunc).values('bucket', 'currency').annotate(
        amount=Sum('total_amount'), order_count=Count('id')
    ).order_by('bucket', 'currency'):
        bucket = row['bucket'].strftime(style)
        grouped[bucket].append({'currency': row['currency'], 'amount': row['amount']})
        counts[bucket] += row['order_count']
    result, cumulative = [], Decimal('0')
    for bucket in sorted(grouped):
        amount = _to_aed(grouped[bucket])['amount']
        # One missing rate withholds every later running total too.
        cumulative = None if amount is None or cumulative is None else cumulative + _decimal(amount)
        result.append({
            key: bucket, 'amount': amount, 'order_count': counts[bucket],
            'cumulative_amount': str(cumulative) if cumulative is not None else None,
        })
    return result


def _current_day(focus, period_start, period_end, today):
    """Today, kept inside the chosen period and month; a chosen day wins."""
    if focus['day']:
        return date.fromisoformat(focus['day'])
    if period_end:
        today = min(today, period_end)
    if period_start:
        today = max(today, period_start)
    if focus['month']:
        first = date.fromisoformat(f"{focus['month']}-01")
        today = min(max(today, first), first.replace(day=monthrange(first.year, first.month)[1]))
    return today


def _order_status(pos):
    counts = dict(pos.values('status').annotate(count=Count('id')).values_list('status', 'count'))
    total = sum(counts.values())
    return {
        'total': total,
        'statuses': [
            {
                'status': status,
                'label': label,
                'count': counts.get(status, 0),
                'percent': round(counts.get(status, 0) / total * 100, 1) if total else None,
            }
            for status, label in PurchaseOrder.STATUS_CHOICES
        ],
    }


def _supplier_readiness(vendors, watch):
    total = len(vendors)
    incomplete_master_data = sum(
        any(not getattr(vendor, field, None) for field, _ in VENDOR_REQUIRED_FIELDS)
        for vendor in vendors
    )
    complete = total - len(watch)
    return {
        'total': total,
        'complete': complete,
        'incomplete': len(watch),
        'complete_percent': round(complete / total * 100, 1) if total else None,
        'master_data_complete': total - incomplete_master_data,
        'master_data_incomplete': incomplete_master_data,
        'master_data_complete_percent': round((total - incomplete_master_data) / total * 100, 1) if total else None,
    }


def _purchasing_flow(sets, receipts):
    requisitions = sets['requisitions'].count()
    approved = sets['approved_requisitions'].count()
    issued = sets['issued_orders'].count()
    acknowledged = sets['acknowledged_orders'].count()
    # Coverage uses the same issued-order cohort for numerator and denominator;
    # several accepted receipts for one order still represent one covered PO.
    received_orders = sets['received_orders'].count()
    return {
        'requisitions': requisitions,
        'approved_requisitions': approved,
        'purchase_orders': sets['purchase_orders'].count(),
        'accepted_receipts': receipts.filter(status='accepted').count(),
        'issued_purchase_orders': issued,
        'supplier_acknowledged_orders': acknowledged,
        'orders_with_accepted_receipts': received_orders,
        'approval_percent': round(approved / requisitions * 100, 1) if requisitions else None,
        'acknowledgement_percent': round(acknowledged / issued * 100, 1) if issued else None,
        'receipt_coverage_percent': round(received_orders / issued * 100, 1) if issued else None,
        'cohort_description': 'Requisitions by creation date; purchase orders by PO date within the selected period.',
        'receipt_cohort_description': 'Acknowledgement and accepted-receipt coverage use issued POs in the selected period, including their subsequent receipts.',
    }


def _recent_decisions(prs, pos):
    rows = []
    for pr in prs.filter(approved_at__isnull=False).select_related('approved_by').order_by('-approved_at')[:10]:
        rows.append({
            'record': pr.pr_number,
            'title': pr.title or pr.product_service or 'Purchase requisition',
            'type': 'PR approved',
            'supplier': pr.vendor.name if pr.vendor else None,
            'status': 'approved',
            'owner': pr.approved_by.get_full_name() if pr.approved_by else None,
            'decided_at': pr.approved_at.isoformat(),
            'href': f'/procurement/requisitions/{pr.id}',
        })
    for po in pos.filter(approved_at__isnull=False).select_related('approved_by').order_by('-approved_at')[:10]:
        rows.append({
            'record': po.po_number,
            'title': po.title,
            'type': 'PO approved',
            'supplier': po.vendor.name,
            'status': 'approved',
            'owner': po.approved_by.get_full_name() if po.approved_by else po.approved_by_name or None,
            'decided_at': po.approved_at.isoformat(),
            'href': f'/procurement/orders/{po.id}',
        })
    return sorted(rows, key=lambda row: row['decided_at'], reverse=True)[:5]


def _cycle_metrics(prs, pos, receipts):
    approval_days = [
        (pr.approved_at - pr.created_at).total_seconds() / 86400
        for pr in prs.filter(approved_at__isnull=False)
        if pr.created_at and pr.approved_at and pr.approved_at >= pr.created_at
    ]
    acknowledgement_days = [
        (po.confirmation_date - po.po_date).days
        for po in pos.filter(confirmation_date__isnull=False)
        if po.confirmation_date >= po.po_date
    ]
    inspected = receipts.exclude(status='pending')
    inspection_days = [
        (receipt.updated_at.date() - receipt.receipt_date).days
        for receipt in inspected
        if receipt.updated_at
    ]
    delivery_population = pos.filter(
        status='completed', expected_delivery__isnull=False, actual_delivery__isnull=False
    )
    completed_orders = pos.filter(status='completed')
    on_time = delivery_population.filter(actual_delivery__lte=F('expected_delivery')).count()
    delivery_count = delivery_population.count()
    return {
        'pr_approval_median_days': round(median(approval_days), 1) if approval_days else None,
        'supplier_ack_median_days': round(median(acknowledgement_days), 1) if acknowledgement_days else None,
        'inspection_median_days': round(median(inspection_days), 1) if inspection_days else None,
        'on_time_delivery_percent': round(on_time / delivery_count * 100, 1) if delivery_count else None,
        'on_time_delivery_numerator': on_time,
        'on_time_delivery_population': delivery_count,
        'completed_order_population': completed_orders.count(),
        'completed_with_expected_delivery': completed_orders.filter(expected_delivery__isnull=False).count(),
        'completed_with_actual_delivery': completed_orders.filter(actual_delivery__isnull=False).count(),
        'delivery_reliability_formula': 'On-time completed POs / completed POs with expected and actual delivery dates',
    }


def _report_vendors(scoped, focused, prs, pos):
    related = set(pos.values_list('vendor_id', flat=True)) | set(prs.values_list('vendor_id', flat=True))
    if focused['supplier']:
        related = {focused['supplier']}
    elif not related - {None} and scoped['scope']['type'] == 'portfolio' and not any(focused.values()):
        return list(Vendor.objects.all())
    return list(Vendor.objects.filter(id__in=related))


def _order_row(po):
    return {
        'id': str(po.id), 'record': po.po_number, 'title': po.title, 'supplier': po.vendor.name,
        'project': po.enterprise_project.code if po.enterprise_project else None,
        'status': po.get_status_display(), 'date': _iso(po.po_date),
        'currency': (po.currency or '').upper(), 'value': str(_decimal(po.total_amount)),
        'href': f'/procurement/orders/{po.id}',
    }


def _requisition_row(pr):
    # Match the recommendation register: its total price, and an approved PR stays "Approved" after conversion.
    amount, currency = price_or_budget(pr.total_price, pr.currency, pr.estimated_budget, pr.price_remarks_data)
    status = canonicalize_pr_status(pr.status)
    label = 'Approved' if status == 'converted' else dict(PurchaseRequisition.STATUS_CHOICES).get(status, status)
    return {
        'id': str(pr.id), 'record': pr.pr_number, 'title': pr.title or pr.product_service or 'Purchase requisition',
        'supplier': pr.vendor.name if pr.vendor else pr.supplier_name or None,
        'project': pr.enterprise_project.code if pr.enterprise_project else None,
        'status': label, 'date': pr.created_at.date().isoformat(),
        'currency': (currency or '').upper(), 'value': str(_decimal(amount)) if amount is not None else None,
        'href': f'/procurement/requisitions/{pr.id}',
    }


def _receipt_row(receipt):
    order = receipt.purchase_order
    return {
        'id': str(receipt.id), 'record': receipt.receipt_number, 'title': f'Delivery for {order.po_number}',
        'supplier': order.vendor.name, 'project': order.enterprise_project.code if order.enterprise_project else None,
        'status': receipt.get_status_display(), 'date': _iso(receipt.receipt_date),
        'currency': None, 'value': None, 'href': f'/procurement/receipts?receipt={receipt.id}',
    }


def build_records(user, params):
    """List exactly the documents counted by one dashboard number."""
    key = (params.get('set') or '').strip()
    if key not in RECORD_SETS:
        raise ValueError('The requested dashboard list does not exist.')
    kind, label = RECORD_SETS[key]
    scoped, focus = _scope_querysets(user, params), _parse_focus(params)
    focused = _apply_focus(scoped, focus)
    prs, pos, receipts = focused['requisitions'], focused['orders'], focused['receipts']
    today = timezone.localdate()
    if kind == 'suppliers':
        vendors = _report_vendors(scoped, focus, prs, pos)
        watch = {row['id']: row for row in _supplier_watch(vendors, today)}
        rows = [
            {
                'id': str(vendor.id), 'record': vendor.name,
                'title': '; '.join(watch[str(vendor.id)]['issues']) if str(vendor.id) in watch else 'No missing data or compliance issue',
                'supplier': None, 'project': None, 'status': vendor.get_status_display(), 'date': None,
                'currency': None, 'value': None, 'href': f'/procurement/vendors?vendor={vendor.id}',
            }
            for vendor in sorted(vendors, key=lambda item: item.name.lower())
            if key == 'suppliers' or str(vendor.id) in watch
        ]
        ids = [row['id'] for row in rows]
        rows = rows[:RECORD_LIMIT]
    else:
        queryset = _document_sets(prs, pos, receipts, today)[key]
        queryset = queryset.order_by({'requisitions': '-created_at', 'orders': '-po_date', 'receipts': 'receipt_date'}[kind], 'pk')
        ids = [str(pk) for pk in queryset.values_list('pk', flat=True)]
        serialize = {'requisitions': _requisition_row, 'orders': _order_row, 'receipts': _receipt_row}[kind]
        rows = [serialize(item) for item in queryset[:RECORD_LIMIT]]
    return {
        'set': key, 'kind': kind, 'label': label, 'count': len(ids), 'ids': ids,
        'results': rows, 'truncated': len(ids) > len(rows), 'scope': scoped['scope'], 'focus': focus,
    }


def build_dashboard(user, params, access=None):
    unfocused = _scope_querysets(user, params)
    focus = _parse_focus(params)
    scoped = _apply_focus(unfocused, focus)
    prs, pos, receipts = scoped['requisitions'], scoped['orders'], scoped['receipts']
    invoices, paid_invoices = scoped['invoices'], scoped['paid_invoices']
    today = timezone.localdate()
    sets = _document_sets(prs, pos, receipts, today)
    approved_prs, commitments = sets['approved_requisitions'], sets['issued_orders']
    actions, action_counts = _grouped_actions(_actions(user, prs, pos, receipts, invoices, today), today, access)
    verified_invoices = invoices.filter(match_status='verified').exclude(procurement_status='rejected')
    invoice_values = _money_rows(verified_invoices, 'total_amount')
    paid_values = _money_rows(paid_invoices, 'paid_amount')
    commitment_values = _money_rows(commitments, 'total_amount')
    commitment_aed = _to_aed(commitment_values)
    approved_values = _requisition_value_rows(approved_prs)
    suppliers = _report_vendors(unfocused, focus, prs, pos)
    supplier_watch = _supplier_watch(suppliers, today)
    # A chart keeps its other bars visible when one of them is selected.
    supplier_orders = _commitments(_apply_focus(unfocused, focus, without='supplier')['orders'])
    supplier_spend = _supplier_spend(supplier_orders)
    supplier_total = _to_aed(_money_rows(supplier_orders, 'total_amount')) if focus['supplier'] else commitment_aed
    total_aed = _decimal(supplier_total['amount'])
    supplier_spend_aed = {
        'currency': REPORTING_CURRENCY,
        'conversion_complete': supplier_total['conversion_complete'],
        'missing_currencies': supplier_total['missing_currencies'],
        'suppliers': [
            {**supplier, 'percent': round(float(_decimal(supplier['amount']) / total_aed * 100), 1) if total_aed else None}
            for supplier in supplier_spend[0]['suppliers']
        ] if supplier_total['conversion_complete'] else [],
    }

    # Days stay inside the reporting period. Years ignore it, so they can be compared.
    all_time = _scope_querysets(user, {key: params.get(key) for key in params if key not in ('period_start', 'period_end')})
    period_orders, all_orders = (
        _commitments(_apply_focus(source, focus, without='month')['orders']) for source in (unfocused, all_time)
    )
    current = _current_day(focus, scoped['period_start'], scoped['period_end'], today)
    period_values = {
        'day': issued_values(period_orders.filter(po_date=current), access),
        'month': issued_values(period_orders.filter(po_date__year=current.year, po_date__month=current.month), access),
        'year': issued_values(all_orders.filter(po_date__year=current.year), access),
    }
    issued_periods = {
        # The day, month and year that the Daily, Monthly and Yearly choices show.
        'current': {'day': current.isoformat(), 'month': current.strftime('%Y-%m'), 'year': current.strftime('%Y')},
        **{
            kind: {grain: values[kind] for grain, values in period_values.items()}
            for kind in ('projects', 'suppliers', 'services')
        },
        'days': _issued_periods(period_orders, F('po_date'), 'day', '%Y-%m-%d'),
        'years': _issued_periods(all_orders, TruncYear('po_date'), 'year', '%Y'),
        'date_basis': 'Purchase order date',
    }

    project_links = {
        'requisitions_unlinked': prs.filter(enterprise_project__isnull=True).count(),
        'orders_unlinked': pos.filter(enterprise_project__isnull=True).count(),
    }
    metrics = {
        'approved_requisition_value': approved_values,
        'po_commitment': commitment_values,
        'po_commitment_aed': commitment_aed,
        'invoiced_value': invoice_values,
        'received_value': None,
        'paid_value': paid_values,
        'realized_savings': None,
        'counts': {
            'requisitions': prs.count(),
            'pending_approvals': sets['pending_approvals'].count(),
            'purchase_orders': pos.count(),
            'open_purchase_orders': pos.exclude(status__in=['completed', 'cancelled']).count(),
            'pending_inspections': sets['pending_inspections'].count(),
            'invoice_match_exceptions': invoices.filter(match_status='exception').count(),
            'overdue_deliveries': sets['overdue_orders'].count(),
            'my_actions': action_counts['mine'],
            'all_exceptions': len(actions),
            'active_suppliers': Vendor.objects.filter(status='active').count(),
            'draft_purchase_orders': sets['draft_orders'].count(),
            'supplier_watch': len(supplier_watch),
        },
        'cycle_time': _cycle_metrics(prs, pos, receipts),
    }
    return {
        'schema_version': '1.0',
        'definition_version': DEFINITION_VERSION,
        'generated_at': timezone.now().isoformat(),
        'as_of_date': today.isoformat(),
        'scope': scoped['scope'],
        'focus': focus,
        'terminology': TERMINOLOGY,
        'metrics': metrics,
        'actions': actions[:ACTION_LIMIT],
        'action_counts': action_counts,
        'supplier_spend': supplier_spend,
        'supplier_spend_aed': supplier_spend_aed,
        'spend_trend': _spend_trend(
            period_orders,
            scoped['period_start'], scoped['period_end'], today,
        ),
        'issued_periods': issued_periods,
        'purchase_order_status': _order_status(_apply_focus(unfocused, focus, without='po_status')['orders']),
        'supplier_readiness': _supplier_readiness(suppliers, supplier_watch),
        'purchasing_flow': _purchasing_flow(sets, receipts),
        'order_analysis': build_order_analysis(commitments, today, access),
        'recent_decisions': _recent_decisions(prs, pos),
        'supplier_watch': supplier_watch[:20],
        'data_quality': {
            **project_links,
            'canonical_project_link_percent': round(
                100 * (prs.count() + pos.count() - sum(project_links.values())) / (prs.count() + pos.count())
            ) if prs.count() + pos.count() else 100,
            'limitations': [
                'Executive commitment and supplier-spend totals use the controlled Finance FX-to-AED rate table.',
                'AED totals are withheld when a source currency has no configured Finance conversion rate.',
                'Received value remains unavailable until receipt lines have governed accepted quantity and unit-value data.',
                'Invoiced value includes only linked invoices with Verified match status; paid value uses recorded Finance payment postings.',
                'Predictive supplier risk and savings opportunity are intentionally excluded.',
            ],
        },
    }


@transaction.atomic
def create_snapshot(user, params):
    payload = build_dashboard(user, params)
    scope = payload['scope']
    snapshot = ProcurementReportingSnapshot.objects.create(
        definition_version=DEFINITION_VERSION,
        scope={**scope, 'focus': payload['focus']} if any(payload['focus'].values()) else scope,
        period_start=scope['period_start'],
        period_end=scope['period_end'],
        reporting_currency=REPORTING_CURRENCY,
        payload=payload,
        created_by=user,
    )
    metric_rows = []
    for metric_key, result in payload['metrics'].items():
        metric_rows.append(ProcurementCalculationAudit(
            snapshot=snapshot,
            metric_key=metric_key,
            definition_version=DEFINITION_VERSION,
            inputs={'scope': scope, 'as_of_date': payload['as_of_date']},
            result={'value': result},
        ))
    ProcurementCalculationAudit.objects.bulk_create(metric_rows)
    return snapshot
