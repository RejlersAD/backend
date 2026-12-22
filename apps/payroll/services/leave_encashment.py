"""
Leave Encashment Service
========================
Converts each employee's unused monthly leave balance into a monetary
encashment payment, triggered manually by an HR Manager.

Formula (soft-coded constants below):
  days_to_encash  = max(0, earned − taken)  for the target (year, month)
    earned        = the accrual formula for that month (leave_accrual), not the
                    stored monthly row, which is only as fresh as its last recompute
    taken         = workbook leave plus annual leave approved in RADAI that month
  daily_rate      = monthly_salary ÷ ENCASHMENT_WORKING_DAYS
  encashment_pay  = days_to_encash × daily_rate

Salary source:
  Most recent approved MasterPayrollRow for the employee_code, falling back
  to the linked PayrollEmployee live salary components.
  If no salary is found, encashment_pay is set to 0 and the employee_code
  is recorded in the run's missing_salaries list.

Usage:
    from apps.payroll.services.leave_encashment import run_leave_encashment
    result = run_leave_encashment(year=2026, month=7, triggered_by_user=request.user)
"""
from __future__ import annotations

import logging
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction

logger = logging.getLogger(__name__)

User = get_user_model()

# ─────────────────────────────────────────────────────────────────────────────
# SOFT-CODED POLICY CONSTANTS
# Mirror LEAVE_ENCASHMENT_WORKING_DAYS in hrLeave.config.js on the frontend.
# ─────────────────────────────────────────────────────────────────────────────

# Number of working days used to derive the daily salary rate for encashment.
# UAE standard: 22 working days per month.
ENCASHMENT_WORKING_DAYS: int = 22

# Monetary precision — 2 decimal places (AED cents)
_MONEY_PREC = Decimal('0.01')

# Day precision — 4 decimal places (matches EmployeeLeaveMonthly)
_DAY_PREC = Decimal('0.0001')


# ─────────────────────────────────────────────────────────────────────────────
# APPROVED WORKFLOW STAGES — salary from payroll at these stages is reliable
# ─────────────────────────────────────────────────────────────────────────────
_RELIABLE_STAGES = {'frozen', 'hr_approved', 'finance_review', 'finance_approved', 'released'}


def _employee_key(value) -> str:
    return str(value or '').strip().casefold()


def _build_salary_lookup() -> dict[str, Decimal]:
    """
    Return { employee_code → employee_salary } from the most recent
    MasterPayrollRow per employee_code across all reliable payroll sessions.
    """
    from apps.payroll.models import MasterPayrollRow
    from apps.payroll_engine.models import PayrollEmployee

    salary_map: dict[str, Decimal] = {}
    # Order by year desc, month desc so the latest entry wins
    qs = (
        MasterPayrollRow.objects
        .filter(import_session__workflow_stage__in=_RELIABLE_STAGES)
        .select_related('import_session')
        .order_by(
            'employee_code',
            '-import_session__year',
            '-import_session__month',
        )
    )
    for row in qs:
        # Only record the first (most recent) entry per employee_code
        key = _employee_key(row.employee_code)
        if key and key not in salary_map and row.employee_salary > Decimal('0'):
            salary_map[key] = row.employee_salary

    # Salary Management's live employee master is the operational fallback
    # when no approved historical master-payroll export exists yet.
    for employee in PayrollEmployee.objects.filter(is_active=True).only(
        'employee_no', 'basic', 'housing', 'transport', 'home_leave'
    ):
        key = _employee_key(employee.employee_no)
        gross = employee.default_gross
        if key and key not in salary_map and gross > Decimal('0'):
            salary_map[key] = gross
    return salary_map


class EncashmentAlreadyRunError(Exception):
    """Raised when an encashment run already exists for the requested period."""


class EncashmentPeriodError(ValueError):
    """Raised when the requested period has not started yet."""


def _completed_preview(run) -> list[dict]:
    """The amounts a completed run actually recorded, not a fresh calculation."""
    from apps.payroll.models import EmployeeLeaveMonthly
    preview = []
    for monthly in EmployeeLeaveMonthly.objects.filter(
        record__year=run.year, month=run.month,
    ).select_related('record').order_by('record__employee_name'):
        days, pay = monthly.encashed, monthly.encashment_pay
        preview.append({
            'employee_code': monthly.record.employee_code or '',
            'employee_name': monthly.record.employee_name,
            'earned':        float(monthly.earned),
            'taken':         float(monthly.taken),
            'days_encashed': float(days),
            'monthly_salary': None,
            'daily_rate':    float((pay / days).quantize(_MONEY_PREC, rounding=ROUND_HALF_UP)) if days else 0.0,
            'encashment_pay': float(pay),
        })
    return preview


def run_leave_encashment(
    year: int,
    month: int,
    triggered_by_user: Optional[User] = None,
    dry_run: bool = False,
) -> dict:
    """
    Execute the monthly leave encashment for (year, month).

    Parameters
    ----------
    year, month         : Target period.
    triggered_by_user   : Django User who triggered the run (HR Manager).
    dry_run             : If True, compute everything but do NOT write to DB.

    Returns
    -------
    dict with keys:
      records_processed   : int
      total_days_encashed : Decimal
      total_pay           : Decimal
      missing_salaries    : list[str]  — employee_codes with no salary
      preview             : list[dict] — per-employee detail (always returned)
      dry_run             : bool

    Raises
    ------
    EncashmentAlreadyRunError  : if a successful run already exists for (year, month)
    EncashmentPeriodError      : if (year, month) has not started yet
    """
    from apps.payroll.models import LeaveEncashmentRun
    from apps.payroll.services.leave_accrual import accrual_today

    # Partial runs have already changed leave ledgers and must not be
    # posted again. The period itself is the idempotency boundary.
    existing = LeaveEncashmentRun.objects.filter(year=year, month=month).first()
    if existing and dry_run:
        return {
            'records_processed':   existing.records_processed,
            'total_days_encashed': float(existing.total_days_encashed),
            'total_pay':           float(existing.total_pay),
            'missing_salaries':    existing.missing_salaries,
            'preview':             _completed_preview(existing),
            'dry_run':             True,
        }
    if existing:
        raise EncashmentAlreadyRunError(
            f'Encashment for {year}-{month:02d} already completed on {existing.executed_at.date()}.'
        )
    if dry_run:
        return _calculate_encashment(year, month)

    # Each period can be run once, so an empty run for a future month would
    # block the real one.
    today = accrual_today()
    if (year, month) > (today.year, today.month):
        raise EncashmentPeriodError(f'{year}-{month:02d} has not started yet. Choose the current or an earlier month.')
    try:
        with transaction.atomic():
            # The unique (year, month) row is taken first: a second run started
            # at the same time waits here and fails before touching a balance.
            run = LeaveEncashmentRun.objects.create(year=year, month=month, triggered_by=triggered_by_user)
            return _calculate_encashment(year, month, run=run)
    except IntegrityError as exc:
        if LeaveEncashmentRun.objects.filter(year=year, month=month).exists():
            raise EncashmentAlreadyRunError(f'Encashment for {year}-{month:02d} has already been run.') from exc
        raise


def _calculate_encashment(year: int, month: int, run=None) -> dict:
    """Calculate one period; post it to the ledgers when ``run`` is given."""
    from apps.payroll.models import EmployeeLeaveMonthly, EmployeeLeaveRecord
    from apps.payroll.services.leave_accrual import ANNUAL_LEAVE_DAYS, compute_monthly_earned
    from apps.payroll.services.leave_sync import posted_leave_by_month

    # ── Build salary lookup ───────────────────────────────────────────────────
    salary_map = _build_salary_lookup()
    working_days = Decimal(str(ENCASHMENT_WORKING_DAYS))

    # ── Ledgers of the year; locked while posting so approvals wait ───────────
    records = EmployeeLeaveRecord.objects.filter(year=year).prefetch_related('monthly_breakdown').order_by('pk')
    if run:
        records = records.select_for_update()
    records = sorted(records, key=lambda record: record.employee_name)
    posted = posted_leave_by_month(records)

    records_processed  = 0
    total_days         = Decimal('0')
    total_pay          = Decimal('0')
    missing_salaries   = []
    preview            = []

    # Collect DB updates (applied atomically if not dry_run)
    monthly_updates  = []   # (instance, days, pay)

    for record in records:
        records_processed += 1
        emp_code = record.employee_code or ''
        monthly = next((row for row in record.monthly_breakdown.all() if row.month == month), None)
        monthly = monthly or EmployeeLeaveMonthly(record=record, month=month)
        earned = compute_monthly_earned(
            record.joining_date, year, month, record.annual_entitlement or ANNUAL_LEAVE_DAYS,
        )
        taken = monthly.taken + posted.get(record.pk, {}).get(month, Decimal('0'))

        days_to_encash = max(
            Decimal('0'),
            (earned - taken).quantize(_DAY_PREC, rounding=ROUND_HALF_UP),
        )

        salary = salary_map.get(_employee_key(emp_code))
        if salary is None or salary <= Decimal('0'):
            if emp_code and emp_code not in missing_salaries:
                missing_salaries.append(emp_code)
            daily_rate     = Decimal('0')
            enc_pay        = Decimal('0')
        else:
            daily_rate = (salary / working_days).quantize(_MONEY_PREC, rounding=ROUND_HALF_UP)
            enc_pay    = (days_to_encash * daily_rate).quantize(_MONEY_PREC, rounding=ROUND_HALF_UP)

        total_days += days_to_encash
        total_pay  += enc_pay

        monthly_updates.append((monthly, days_to_encash, enc_pay))

        preview.append({
            'employee_code': emp_code,
            'employee_name': record.employee_name,
            'earned':        float(earned),
            'taken':         float(taken),
            'days_encashed': float(days_to_encash),
            'monthly_salary': float(salary) if salary else None,
            'daily_rate':    float(daily_rate),
            'encashment_pay': float(enc_pay),
        })

    # ── Persist (unless dry run) ───────────────────────────────────────────────
    if run:
        # Update EmployeeLeaveMonthly rows
        for monthly, days, pay in monthly_updates:
            monthly.encashed       = days
            monthly.encashment_pay = pay
            monthly.save(update_fields=None if monthly._state.adding else ['encashed', 'encashment_pay'])

        # Recompute annual totals and monthly running balances after the
        # encashed days are stored, keeping every employee view in sync.
        from apps.payroll.services.leave_accrual import compute_accrual_for_record
        for record in records:
            compute_accrual_for_record(record, year)

        # Complete the audit log
        run.status              = 'partial' if missing_salaries else 'success'
        run.records_processed   = records_processed
        run.total_days_encashed = total_days.quantize(_DAY_PREC)
        run.total_pay           = total_pay.quantize(_MONEY_PREC)
        run.missing_salaries    = missing_salaries
        run.save()

    return {
        'records_processed':   records_processed,
        'total_days_encashed': float(total_days),
        'total_pay':           float(total_pay),
        'missing_salaries':    missing_salaries,
        'preview':             preview,
        'dry_run':             run is None,
    }


def get_encashment_status(year: int, month: int) -> Optional[dict]:
    """
    Return the most recent LeaveEncashmentRun for (year, month), or None.
    """
    from apps.payroll.models import LeaveEncashmentRun
    run = LeaveEncashmentRun.objects.filter(year=year, month=month).first()
    if run is None:
        return None
    return {
        'id':                  str(run.id),
        'year':                run.year,
        'month':               run.month,
        'status':              run.status,
        'executed_at':         run.executed_at.isoformat(),
        'triggered_by':        run.triggered_by.get_full_name() if run.triggered_by else 'System',
        'records_processed':   run.records_processed,
        'total_days_encashed': float(run.total_days_encashed),
        'total_pay':           float(run.total_pay),
        'missing_salaries':    run.missing_salaries,
    }
