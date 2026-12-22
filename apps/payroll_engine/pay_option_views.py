"""UAE pay options: review a proposal, then send it to Payroll > Adjustments."""
import logging

from django.http import HttpResponse
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from .config import ADJUSTMENT_WRITE_ROLE_CODES
from .services import company_cost_items, pay_options, payroll_reports
from .services import salary_advances as advances
from .views import PayrollAdjustmentWritePermission, PayrollAnalyticsViewPermission, _user_has_any_role

logger = logging.getLogger(__name__)


def _require(key):
    try:
        pay_options.require_switched_on(key)
    except LookupError:
        raise NotFound('This pay option is switched off.')


def _audit(request, title, details):
    try:
        from apps.rbac.utils import create_audit_log
        create_audit_log(user=request.user, action='create', resource_type='PayrollAdjustment',
                         resource_repr=title, metadata=details,
                         ip_address=request.META.get('REMOTE_ADDR'), user_agent=request.META.get('HTTP_USER_AGENT', ''))
    except Exception:
        logger.exception('UAE pay option audit log failed')


def _request(key, data):
    """(year, month, inputs), after checking that the option is switched on."""
    _require(key)
    today = timezone.localdate()
    try:
        year, month = int(data.get('year') or today.year), int(data.get('month') or today.month)
    except (TypeError, ValueError):
        year = month = 0
    if not (2000 <= year <= 2100 and 1 <= month <= 12):
        raise ValidationError({'detail': 'Select a valid payroll month.'})
    return year, month, pay_options.clean_inputs(data)


@api_view(['GET'])
@permission_classes([PayrollAnalyticsViewPermission])
def pay_option_proposal(request, key):
    year, month, inputs = _request(key, request.query_params)
    return Response({**pay_options.public(pay_options.build_proposal(key, year, month, inputs)),
                     'can_send': _user_has_any_role(request.user, ADJUSTMENT_WRITE_ROLE_CODES)})


@api_view(['POST'])
@permission_classes([PayrollAdjustmentWritePermission])
def pay_option_send(request, key):
    year, month, inputs = _request(key, request.data)
    codes = request.data.get('employee_nos')
    if not isinstance(codes, list):
        raise ValidationError({'detail': 'Select at least one person.'})
    result = pay_options.send_to_payroll(key, year, month, codes, inputs=inputs, user=request.user)
    _audit(request, f'{pay_options.TITLES[key]} → payroll {year}-{month:02d}', result)
    return Response(result, status=201 if result['created'] else 200)


class ReadOrWritePermission(PayrollAdjustmentWritePermission):
    """Everyone who may open payroll can read; only adjustment writers can change anything."""

    def has_permission(self, request, view):
        if request.method == 'GET':
            return PayrollAnalyticsViewPermission().has_permission(request, view)
        return super().has_permission(request, view)


@api_view(['GET', 'POST'])
@permission_classes([ReadOrWritePermission])
def salary_advances(request):
    _require('salary-advance')
    if request.method == 'GET':
        return Response({**advances.list_advances(),
                         'can_send': _user_has_any_role(request.user, ADJUSTMENT_WRITE_ROLE_CODES)})
    result = advances.create_advance(request.data, user=request.user)
    if result['created']:
        _audit(request, f"Salary advance {result['reference']}", result)
    return Response(result, status=201 if result['created'] else 200)


@api_view(['GET'])
@permission_classes([PayrollAnalyticsViewPermission])
def company_costs(request):
    year, month, inputs = _request('company-costs', request.query_params)
    report = payroll_reports.company_costs(year, month, inputs['rate'])
    if request.query_params.get('file') != 'csv':
        return Response(report)
    response = HttpResponse(payroll_reports.company_costs_csv(report), content_type='text/csv; charset=utf-8')
    response['Content-Disposition'] = f'attachment; filename="company_costs_{year}-{month:02d}.csv"'
    response['Cache-Control'] = 'private, no-store'
    return response


@api_view(['GET', 'POST'])
@permission_classes([ReadOrWritePermission])
def company_cost_list(request):
    _require('company-costs')
    if request.method == 'GET':
        return Response({**company_cost_items.list_costs(),
                         'can_edit': _user_has_any_role(request.user, ADJUSTMENT_WRITE_ROLE_CODES)})
    result = company_cost_items.add_costs(request.data, user=request.user)
    _audit(request, 'Company cost added', result)
    return Response(result, status=201 if result['created'] else 200)


@api_view(['DELETE'])
@permission_classes([PayrollAdjustmentWritePermission])
def company_cost_item(request, pk):
    _require('company-costs')
    if not company_cost_items.remove_cost(pk):
        raise NotFound('This cost was already removed.')
    _audit(request, 'Company cost removed', {'id': pk})
    return Response(status=204)


@api_view(['GET', 'POST'])
@permission_classes([ReadOrWritePermission])
def emiratisation(request):
    if request.method == 'POST':
        _require('emiratisation')
        levels = request.data.get('levels')
        saved = payroll_reports.set_skill_levels(levels)
        _audit(request, 'Skill levels updated', {'levels': levels})
        return Response({'saved': saved})
    year, month, _ = _request('emiratisation', request.query_params)
    return Response({**payroll_reports.emiratisation(year, month),
                     'can_edit': _user_has_any_role(request.user, ADJUSTMENT_WRITE_ROLE_CODES)})
