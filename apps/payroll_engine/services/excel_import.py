"""Excel import for the Payroll Engine.

Two modes:

* ``import_master_roster(file)`` — reads sheet #1 (master roster) and
  upserts PayrollEmployee rows. The fixed-earning columns (Basic,
  Housing, Transport, Home Leave) and any Other Pay / Salary Deduction
  free-form columns are loaded as PayrollAdjustment rows when
  ``include_adjustments=True``.
* ``import_full_payroll(file, year, month)`` — does the above PLUS
  immediately calls run_generator to produce a Draft PayrollRun for the
  given period.
* ``import_adjustments(file, year, month)`` — reads a roster-shaped
  sheet but only persists the Other Pay / Deduction columns as
  PayrollAdjustment rows for the target period.

Column positions are driven entirely by
``apps.payroll_engine.catalog.EXCEL_MASTER_COLUMN_MAP``.
"""
from __future__ import annotations
import datetime as _dt
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Iterable

from django.db import transaction

from .. import catalog
from ..config import DEFAULT_EMPLOYEE_HOURS
from ..models import PayrollAdjustment, PayrollEmployee, PayrollRun
from .calculator import quantize, to_decimal
from .pay_items import excel_adjustments, pair_with_lines


class PayrollIdentityConflict(ValueError):
    """An import row conflicts with an existing canonical payroll identity."""


class PayrollImportConflict(ValueError):
    """The file cannot be applied without losing or doubling pay items."""


@dataclass
class ImportSummary:
    employees_created: int = 0
    employees_updated: int = 0
    adjustments_created: int = 0
    items_kept: int = 0
    rows_skipped: int = 0
    warnings: list = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            'employees_created':    self.employees_created,
            'employees_updated':    self.employees_updated,
            'adjustments_created':  self.adjustments_created,
            'items_kept':           self.items_kept,
            'rows_skipped':         self.rows_skipped,
            'warnings':             list(self.warnings),
        }


def _open_workbook(file_or_path):
    """Lazy openpyxl import (heavy dep)."""
    import openpyxl
    if hasattr(file_or_path, 'read'):
        return openpyxl.load_workbook(file_or_path, data_only=True)
    return openpyxl.load_workbook(str(file_or_path), data_only=True)


def _row_dict(ws, row_idx: int) -> dict:
    """Pull a row out of the master sheet keyed by canonical field name."""
    out = {}
    for col_idx, field_name in catalog.EXCEL_MASTER_COLUMN_MAP.items():
        out[field_name] = ws.cell(row_idx, col_idx).value
    return out


def _is_data_row(row: dict) -> bool:
    """A row is a real employee row if it has both an employee_no AND a name.
    Skips header / blank / TOTAL footer rows."""
    name = (row.get('full_name') or '')
    if not name or str(name).strip().upper() == catalog.EXCEL_MASTER_TOTAL_LABEL:
        return False
    emp_no = row.get('employee_no')
    if emp_no in (None, '', 0):
        return False
    return True


def _normalise_date(value):
    if value in (None, '', 0):
        return None
    if isinstance(value, _dt.datetime):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    return None


def _normalise_str(value, max_len: int = 255) -> str:
    if value in (None, ''):
        return ''
    return str(value).strip()[:max_len]


def _upsert_employee(row: dict, summary: ImportSummary) -> PayrollEmployee:
    emp_no = str(row['employee_no']).strip()
    # Employee numbers are the shared identity across RBAC, biometric,
    # leave, timesheet and payroll modules. Preserve that relationship during
    # every roster import instead of creating disconnected payroll records.
    from apps.hr_core.identity import EmployeeIdentityService
    canonical_employee = EmployeeIdentityService.resolve(emp_no)
    if not canonical_employee:
        raise PayrollIdentityConflict(
            f'Employee number {emp_no} does not exist in the Employee Directory. '
            'Create or correct the canonical employee before importing payroll data.'
        )
    defaults = {
        'full_name':         _normalise_str(row.get('full_name')),
        'mol_no':            _normalise_str(row.get('mol_no'), 32),
        'iban':              _normalise_str(row.get('iban'), 64),
        'bank_name':         _normalise_str(row.get('bank_name'), 128),
        'routing_code':      _normalise_str(row.get('routing_code'), 64),
        'department':        _normalise_str(row.get('department'), 128),
        'discipline':        _normalise_str(row.get('discipline'), 128),
        'designation':       _normalise_str(row.get('designation'), 128),
        'grade':             _normalise_str(row.get('grade'), 128),
        'nationality_group': _normalise_str(row.get('nationality_group'), 64),
        'joining_date':      _normalise_date(row.get('joining_date')),
        'hours':             to_decimal(row.get('hours')) or DEFAULT_EMPLOYEE_HOURS,
        'basic':             to_decimal(row.get('basic')),
        'housing':           to_decimal(row.get('housing')),
        'transport':         to_decimal(row.get('transport')),
        'home_leave':        to_decimal(row.get('home_leave')),
        'default_payment_mode': catalog.normalise_payment_mode(row.get('payment_mode')),
        'is_active':         True,
    }
    was_enabled = canonical_employee.payroll_enabled
    from . import compensation
    before = compensation.snapshot(canonical_employee)
    from .work_from_home import allowances_to_keep
    defaults.update(allowances_to_keep(canonical_employee.pk, before, defaults))
    field_map = {
        'full_name': 'payroll_full_name', 'mol_no': 'payroll_mol_no',
        'routing_code': 'payroll_routing_code', 'discipline': 'payroll_discipline',
        'grade': 'payroll_grade', 'nationality_group': 'payroll_nationality_group',
        'hours': 'payroll_hours', 'basic': 'payroll_basic', 'housing': 'payroll_housing',
        'transport': 'payroll_transport', 'home_leave': 'payroll_home_leave',
        'default_payment_mode': 'payroll_payment_mode', 'is_active': 'payroll_enabled',
    }
    for source, value in defaults.items():
        target = field_map.get(source, source)
        if source == 'joining_date':
            target = 'join_date'
        setattr(canonical_employee, target, value)
    canonical_employee.save()
    employee = PayrollEmployee.objects.get(pk=canonical_employee.pk)
    created = not was_enabled
    if was_enabled:
        compensation.note_direct_change(employee, before, reason='Changed by a payroll file import')
    if created:
        summary.employees_created += 1
    else:
        summary.employees_updated += 1
    return employee


def _plain(text) -> str:
    """Lower-case text with single spaces, for comparing Excel cells with RADAI items."""
    return ' '.join(str(text or '').split()).lower()


class _PeriodItems:
    """Applies the Other Pay / Deduction columns next to the items RADAI already holds.

    A downloaded master sheet adds every payslip item into one amount and joins
    their descriptions with "; ". On re-import, items named in that text are
    recognised and only the rest of the amount becomes a new item. Items the file
    does not name are kept. Items from an earlier import are replaced, but only for
    employees who are in the new file.

    The caller must rebuild the draft afterwards to put the result on payslips.
    """

    def __init__(self, year: int, month: int, summary: ImportSummary):
        self.year, self.month, self.summary = year, month, summary
        self.run = PayrollRun.objects.select_for_update().filter(year=year, month=month).first()
        if self.run and not self.run.is_editable:
            raise PayrollImportConflict(
                f'Run {self.run.cycle_code} is "{self.run.status}". Only a Draft run can be '
                'replaced by an import. Nothing was imported.'
            )
        self.held: dict = {}
        self.conflicts: list = []

    def _take_over(self, employee) -> list:
        """Withdraw earlier Excel items and return [(kind, text, amount)] still held."""
        period = dict(employee_id=employee.pk, target_year=self.year, target_month=self.month)
        held = []
        slip = self.run.payslips.filter(employee_id=employee.pk).first() if self.run else None
        if slip:
            lines = list(slip.line_items.all())
            applied = list(slip.applied_adjustments.all())
            pairs = pair_with_lines(applied, lines)
            from_excel = set(excel_adjustments().filter(applied_to=slip).values_list('pk', flat=True))
            old = {pairs[pk].pk for pk in from_excel if pk in pairs}
            old |= {line.pk for line in lines if line.source == catalog.LineItemSource.EXCEL}
            slip.line_items.filter(pk__in=old).delete()
            PayrollAdjustment.objects.filter(pk__in=from_excel).update(
                status=catalog.AdjustmentStatus.CANCELLED, applied_to=None, applied_at=None)
            held += [line for line in lines if line.pk not in old]
        pending = PayrollAdjustment.objects.filter(status=catalog.AdjustmentStatus.PENDING, **period)
        old_pending = list(excel_adjustments().filter(
            status=catalog.AdjustmentStatus.PENDING, **period).values_list('pk', flat=True))
        pending.filter(pk__in=old_pending).update(status=catalog.AdjustmentStatus.CANCELLED)
        held += list(pending.exclude(pk__in=old_pending))
        self.summary.items_kept += len(held)
        return [(item.kind, item.description or item.label, to_decimal(item.amount)) for item in held]

    def _remainder(self, employee, kind, amount, details):
        """Amount and text left after the items already held are taken out."""
        held = self.held[employee.pk]
        original = ' '.join(str(details or '').split())
        left = f'; {original}; '
        # Longest first, so "Bonus" cannot claim part of "Bonus; second half".
        for item in sorted((h for h in held if h[0] == kind), key=lambda h: -len(_plain(h[1]))):
            needle = f'; {_plain(item[1])}; '
            position = left.lower().find(needle) if needle != '; ; ' else -1
            if position < 0:
                continue
            left = f'{left[:position]}; {left[position + len(needle):]}'
            amount -= item[2]
            held.remove(item)
        return quantize(amount), left.strip('; ')

    def add_row(self, row: dict, employee: PayrollEmployee) -> None:
        if employee.pk not in self.held:
            self.held[employee.pk] = self._take_over(employee)
        for kind, amount_field, detail_field, code, default_label in (
            (catalog.LineItemKind.EARNING, 'other_allowance', None, 'other_earning', 'Other Allowance'),
            (catalog.LineItemKind.EARNING, 'other_pay_amount', 'other_pay_details', 'leave_payout', 'Other Earning'),
            (catalog.LineItemKind.DEDUCTION, 'deduction_amount', 'deduction_details', 'other_deduction', 'Deduction'),
        ):
            amount = to_decimal(row.get(amount_field))
            details = row.get(detail_field) if detail_field else ''
            amount, details = self._remainder(employee, kind, amount, details)
            if amount < 0:
                self.conflicts.append(employee.employee_no)
                continue
            if amount == 0:
                continue
            description = _normalise_str(details, 255)
            PayrollAdjustment.objects.create(
                employee_id=employee.pk,
                target_year=self.year,
                target_month=self.month,
                kind=kind,
                component_code=code,
                label=(description.split(' - ')[0].strip() or default_label)[:128],
                description=description,
                amount=amount,
                status=catalog.AdjustmentStatus.PENDING,
            )
            self.summary.adjustments_created += 1

    def finish(self) -> None:
        if self.conflicts:
            raise PayrollImportConflict(
                'Nothing was imported. For these employee numbers the file shows a smaller amount '
                f"than the items already in RADAI: {', '.join(sorted(set(self.conflicts)))}. "
                'Change or remove the item in RADAI, then download the sheet again.'
            )


def _iter_data_rows(ws) -> Iterable[tuple[int, dict]]:
    start = catalog.EXCEL_MASTER_DATA_START_ROW
    for r in range(start, ws.max_row + 1):
        row = _row_dict(ws, r)
        if not _is_data_row(row):
            continue
        yield r, row


# ── Public entry points ─────────────────────────────────────────────
@transaction.atomic
def import_master_roster(file_or_path) -> ImportSummary:
    """Upsert PayrollEmployee rows from the first sheet of the workbook.
    Does NOT create adjustments. Use import_full_payroll for that.
    """
    summary = ImportSummary()
    wb = _open_workbook(file_or_path)
    ws = wb[wb.sheetnames[0]]
    for _, row in _iter_data_rows(ws):
        _upsert_employee(row, summary)
    return summary


@transaction.atomic
def import_full_payroll(file_or_path, year: int, month: int) -> ImportSummary:
    """Upsert employees AND queue per-employee adjustments for (year, month)
    based on the Other Pay / Deduction columns in the master sheet.
    Call run_generator.generate_monthly_run(year, month) afterwards to
    create the Draft PayrollRun.
    """
    from .adjustment_period import require_current_or_future
    require_current_or_future(year, month)
    summary = ImportSummary()
    wb = _open_workbook(file_or_path)
    ws = wb[wb.sheetnames[0]]
    items = _PeriodItems(year, month, summary)
    for _, row in _iter_data_rows(ws):
        employee = _upsert_employee(row, summary)
        items.add_row(row, employee)
    items.finish()
    return summary


@transaction.atomic
def import_adjustments(file_or_path, year: int, month: int) -> ImportSummary:
    """Only the Other Pay / Deduction columns get persisted. Items
    from an earlier upload are replaced for the employees in the file; items
    added in RADAI are kept. Rebuild the draft afterwards. Employees that don't exist yet get auto-created from
    the row (so HR doesn't have to seed master separately).
    """
    from .adjustment_period import require_current_or_future
    require_current_or_future(year, month)
    summary = ImportSummary()
    wb = _open_workbook(file_or_path)
    ws = wb[wb.sheetnames[0]]
    items = _PeriodItems(year, month, summary)
    for _, row in _iter_data_rows(ws):
        emp_no = str(row['employee_no']).strip()
        employee = PayrollEmployee.objects.filter(employee_no=emp_no).first()
        if not employee:
            employee = _upsert_employee(row, summary)
        items.add_row(row, employee)
    items.finish()
    return summary
