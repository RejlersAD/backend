"""Payment files: who is paid by which file, and when a file may be used.

A person is in one file at most. Files are always compared with the payroll as it
stands now, so a file made before a change cannot be downloaded after it.
"""
from __future__ import annotations

from decimal import Decimal

from django.db.models import Count, Sum

from apps.rbac.approval_eligibility import approval_access, has_business_position

from .. import catalog
from ..config import CURRENCY
from ..models import PayrollEmployee, PayrollPaymentBatch
from .profile_records import emirates_ids
from .workflow import _positions

PAYABLE_STATUSES = (catalog.Status.FINANCE_APPROVED, catalog.Status.RELEASED)
FILE_LABELS = {'wps': 'WPS', 'bank': 'bank transfer'}
# The bank may already hold these files.
LEFT_RADAI = ('exported', 'submitted', 'accepted')


class PaymentFileError(Exception):
    """The file cannot be made or used. ``code`` lets the screen offer a next step."""

    def __init__(self, message, code='payment_refused'):
        super().__init__(message)
        self.code = code


def can_prepare_payments(user) -> bool:
    """The same people who can approve payroll for Finance."""
    return (approval_access(user, 'payroll')
            and has_business_position(user, _positions(catalog.Status.FINANCE_APPROVED)))


def _verified_ids(run) -> dict:
    return emirates_ids(run.payslips.values_list('employee__user_id', flat=True))


def payment_records(run, batch_type) -> list:
    verified = _verified_ids(run)
    return [{
        'employee_no': slip.employee.employee_no,
        'employee_name': slip.snapshot_full_name,
        'emirates_id': slip.employee.emirates_id or verified.get(slip.employee.user_id, ''),
        'mol_no': slip.employee.mol_no,
        'iban': slip.snapshot_iban or slip.employee.iban,
        'routing_code': slip.employee.routing_code,
        'amount': str(slip.net_payable),
        'currency': CURRENCY,
        'period': run.cycle_code,
        'payment_method': slip.payment_mode,
    } for slip in run.payslips.select_related('employee').order_by('employee__employee_number')
        if slip.net_payable > 0 and catalog.payment_file_for(slip.payment_mode) == batch_type]


def coverage(run) -> dict:
    """How many paid people each file holds, and how many are in neither."""
    counts = {'wps': 0, 'bank': 0, 'outside_files': 0, 'nothing_to_pay': 0}
    for mode, net in run.payslips.values_list('payment_mode', 'net_payable'):
        counts['nothing_to_pay' if net <= 0
               else catalog.payment_file_for(mode) or 'outside_files'] += 1
    return counts


def compliance_findings(run) -> list:
    findings = []
    payslips = run.payslips.select_related('employee').all()
    verified = _verified_ids(run)

    def add(severity, code, message, slip=None):
        finding = {'severity': severity, 'code': code, 'message': message}
        if slip is not None:
            finding['employee_no'] = slip.employee.employee_no
        findings.append(finding)

    for slip in payslips:
        employee = slip.employee
        required = [('emirates_id', 'Emirates ID'), ('mol_no', 'MOL number')]
        if catalog.payment_file_for(slip.payment_mode):  # cash and cheque need no account
            required.insert(0, ('iban', 'IBAN'))
        if not catalog.payment_mode_code(slip.payment_mode):
            add('error', 'unknown_payment_method',
                'The payment method is missing or not recognised, so this person would be in no payment file.', slip)
        for field, label in required:
            if not (getattr(employee, field, '') or field == 'emirates_id' and verified.get(employee.user_id)):
                add('error', f'missing_{field}', f'{label} is required for UAE payroll processing.', slip)
        if slip.snapshot_iban and employee.iban and slip.snapshot_iban != employee.iban:
            add('warning', 'iban_changed',
                'The IBAN changed after this payslip was made. The payment file uses the older one.', slip)
        if slip.net_payable < 0:
            add('error', 'negative_net_pay', 'Net pay cannot be negative.', slip)
        if slip.net_payable == 0:
            add('warning', 'zero_net_pay', 'Net pay is zero; confirm exclusion or unpaid status.', slip)
    for item in (PayrollEmployee.objects.exclude(iban='').values('iban')
                 .annotate(count=Count('pk')).filter(count__gt=1)):
        add('warning', 'duplicate_iban', f"IBAN is shared by {item['count']} payroll employees.")
    slip_total = payslips.aggregate(total=Sum('net_payable'))['total'] or Decimal('0')
    if slip_total != run.total_net:
        add('error', 'run_total_mismatch',
            f'Run net total {run.total_net} does not reconcile to payslips {slip_total}.')
    return findings


def prepare_batch(run, batch_type, *, user, replace_downloaded=False):
    """Create or refresh one file. The caller holds the lock on ``run``."""
    if run.status not in PAYABLE_STATUSES:
        raise PaymentFileError('Finance approval is required before payment file generation.')
    latest_check = run.compliance_checks.first()
    if not latest_check or latest_check.status == 'failed':
        raise PaymentFileError('A passing payroll compliance check is required.')
    # The stored check may be older than the last payroll or employee change.
    errors = sum(1 for finding in compliance_findings(run) if finding['severity'] == 'error')
    if errors:
        raise PaymentFileError(f'Details changed since the last compliance check, and there are now {errors} '
                               'error(s). Run the check again and correct them.')

    records = payment_records(run, batch_type)
    if not records and not run.payment_batches.filter(batch_type=batch_type).exists():
        raise PaymentFileError(f'No one on this run is paid by {FILE_LABELS[batch_type]}, so there is no file to make.')

    batch = run.payment_batches.select_for_update().filter(batch_type=batch_type).first()
    if batch and batch.records == records and batch.status != 'rejected':
        return batch
    if batch and batch.status in ('submitted', 'accepted'):
        raise PaymentFileError('This file was already sent to the bank, and payroll has changed since. '
                               'It cannot be replaced, because people could be paid twice.')
    if batch and batch.status == 'exported' and not replace_downloaded:
        raise PaymentFileError('An earlier version of this file was already downloaded, and payroll has changed '
                               'since. Replace it only if the earlier file was not sent to the bank.',
                               code='already_downloaded')

    in_this_file = {record['employee_no'] for record in records}
    for other in run.payment_batches.exclude(batch_type=batch_type).filter(status__in=LEFT_RADAI):
        twice = sorted(in_this_file & {record['employee_no'] for record in other.records})
        if twice:
            raise PaymentFileError(
                f'These employees are already in the {FILE_LABELS[other.batch_type]} file that was downloaded: '
                f"{', '.join(twice)}. They would be paid twice. Make that file again first.")

    missing = [{'employee_no': record['employee_no'], 'field': 'iban'} for record in records if not record['iban']]
    batch, _ = PayrollPaymentBatch.objects.update_or_create(
        run=run, batch_type=batch_type,
        defaults={
            'reference': f'{batch_type.upper()}-{run.cycle_code}-{run.pk}'[:50],
            'records': records, 'record_count': len(records),
            'total_amount': sum(Decimal(record['amount']) for record in records),
            'validation_errors': missing, 'status': 'validated' if records and not missing else 'draft',
            'file_hash': '', 'bank_response': {}, 'submitted_at': None, 'created_by': user,
        },
    )
    return batch


def require_current_batch(run, batch_type):
    """Return the batch only while it still matches the approved payroll."""
    batch = run.payment_batches.select_for_update().filter(batch_type=batch_type).first()
    if not batch or batch.status == 'draft':
        raise PaymentFileError('Generate the payment file first.')
    if run.status not in PAYABLE_STATUSES:
        raise PaymentFileError('This run is no longer approved, so its payment file cannot be used.')
    if batch.records != payment_records(run, batch_type):
        raise PaymentFileError('Payroll changed after this file was made. Generate the file again.')
    return batch
