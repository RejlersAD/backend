"""Approved leave consumption shared by downstream payroll calculations."""
import calendar
from datetime import date, timedelta
from decimal import Decimal


def leave_days_by_month(requests, year):
    """Working days of leave per request and month of ``year``.

    Returns ``[(request, {month: days}), ...]`` in the order given.
    """
    result = []
    for request in requests:
        months = {}
        current = max(date(year, 1, 1), request.start_date)
        while current <= min(date(year, 12, 31), request.end_date):
            if current.weekday() < 5:
                months[current.month] = months.get(current.month, Decimal('0')) + (
                    Decimal('0.5') if request.half_day else Decimal('1'))
            current += timedelta(days=1)
        result.append((request, months))
    return result


def posted_leave_by_month(records):
    """Annual leave approved in RADAI that the imported monthly rows do not hold.

    Approvals post to ``EmployeeLeaveRecord.total_taken`` only; the monthly rows
    keep the HR workbook's figures. The part of ``total_taken`` above the monthly
    sum is therefore what RADAI posted, and is dated here from the approved
    requests, latest decision first (earlier approvals may already be inside a
    later workbook). Returns ``{record.pk: {month: days}}``.
    """
    from apps.payroll.models import LeaveRequest
    outstanding = {}
    for record in records:
        imported = sum((row.taken for row in record.monthly_breakdown.all()), Decimal('0'))
        if record.employee_code and record.total_taken > imported:
            outstanding[(record.employee_code, record.year)] = (record.pk, record.total_taken - imported)
    if not outstanding:
        return {}
    years = {year for _, year in outstanding}
    requests = {}
    for request in LeaveRequest.objects.filter(
        status='APPROVED', leave_type__category='annual',
        employee_code__in={code for code, _ in outstanding},
        start_date__lte=date(max(years), 12, 31), end_date__gte=date(min(years), 1, 1),
    ):
        requests.setdefault(request.employee_code, []).append(request)
    result = {}
    for (code, year), (pk, remaining) in outstanding.items():
        months = {}
        ordered = sorted(requests.get(code, []), reverse=True,
                         key=lambda item: ((item.reviewed_at or item.created_at), str(item.pk)))
        for _, days_by_month in leave_days_by_month(ordered, year):
            for month, days in sorted(days_by_month.items()):
                days = min(days, remaining)
                if days > 0:
                    months[month] = months.get(month, Decimal('0')) + days
                    remaining -= days
        if months:
            result[pk] = months
    return result


def monthly_payroll_leave(year, month):
    from apps.payroll.models import LeaveRequest
    from apps.payroll_engine.catalog import LEAVE_CATEGORIES_FOR_PAYROLL
    first = date(year, month, 1)
    last = date(year, month, calendar.monthrange(year, month)[1])
    result = {}
    requests = LeaveRequest.objects.filter(
        status='APPROVED', start_date__lte=last, end_date__gte=first,
        leave_type__category__in=LEAVE_CATEGORIES_FOR_PAYROLL.values(),
    ).select_related('leave_type')
    for request in requests:
        if not request.employee_code:
            continue
        days = Decimal('0')
        current = max(first, request.start_date)
        while current <= min(last, request.end_date):
            if current.weekday() < 5:
                days += Decimal('0.5') if request.half_day else Decimal('1')
            current += timedelta(days=1)
        row = result.setdefault(request.employee_code, {})
        for field, category in LEAVE_CATEGORIES_FOR_PAYROLL.items():
            if category == request.leave_type.category:
                row[field] = row.get(field, Decimal('0')) + days
    return result
