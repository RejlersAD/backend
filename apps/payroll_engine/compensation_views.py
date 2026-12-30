"""Increments, promotions and bonuses on the employee's Compensation tab."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .config import ANALYTICS_VIEW_ROLE_CODES, COMPENSATION_WRITE_ROLE_CODES
from .pay_option_views import _audit
from .services import compensation as service
from .views import SAFE_METHODS, _user_has_any_role


class CompensationPermission(IsAuthenticated):
    """HR, payroll, finance and admin roles read the history; HR and admin roles change it."""

    message = 'Only HR can record increments, promotions and bonuses.'

    def has_permission(self, request, view):
        roles = COMPENSATION_WRITE_ROLE_CODES
        if request.method in SAFE_METHODS:
            roles = roles + ANALYTICS_VIEW_ROLE_CODES
        return super().has_permission(request, view) and _user_has_any_role(request.user, roles)


@api_view(['GET', 'POST'])
@permission_classes([CompensationPermission])
def employee_compensation(request, employee_id):
    """GET the history. POST an entry; with ``preview`` it is only calculated."""
    try:
        if request.method == 'GET':
            return Response(service.overview(
                employee_id, user=request.user,
                can_edit=_user_has_any_role(request.user, COMPENSATION_WRITE_ROLE_CODES)))
        if request.data.get('preview'):
            return Response(service.preview(employee_id, request.data, user=request.user))
        record, created = service.record_change(employee_id, request.data, user=request.user)
    except LookupError:
        raise NotFound('This employee was not found.')
    if created:
        _audit(request, f'Compensation {record.kind} {record.pk}',
               {'record_id': record.pk, 'employee_id': str(record.employee_id), 'kind': record.kind})
    return Response(service.public(record), status=201 if created else 200)


@api_view(['POST'])
@permission_classes([CompensationPermission])
def cancel_compensation(request, pk):
    try:
        record = service.cancel(pk, request.data.get('reason'), user=request.user)
    except LookupError:
        raise NotFound('This entry was not found.')
    _audit(request, f'Compensation {record.kind} {record.pk} cancelled',
           {'record_id': record.pk, 'employee_id': str(record.employee_id), 'cancelled': True})
    return Response(service.public(record))
