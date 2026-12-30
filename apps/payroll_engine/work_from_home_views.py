"""Work From Home screen in Payroll > UAE pay."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from .compensation_views import CompensationPermission
from .config import COMPENSATION_WRITE_ROLE_CODES
from .pay_option_views import _audit, _require
from .services import work_from_home as service
from .views import _user_has_any_role


class WorkFromHomePermission(CompensationPermission):
    message = 'Only HR can change who is on Work From Home.'


def _details(period):
    return {'period_id': period.pk, 'employee_id': str(period.employee_id), 'start_date': str(period.start_date),
            'end_date': str(period.end_date or ''), 'removed': bool(period.cancelled_at)}


@api_view(['GET', 'POST'])
@permission_classes([WorkFromHomePermission])
def work_from_home(request):
    _require('work-from-home')
    created = False
    if request.method == 'POST':
        period, created = service.add_period(request.data, user=request.user)
        if created:
            _audit(request, f'Work From Home {period.pk} added', _details(period))
    return Response(service.overview(
        user=request.user, can_edit=_user_has_any_role(request.user, COMPENSATION_WRITE_ROLE_CODES)),
        status=201 if created else 200)


@api_view(['POST'])
@permission_classes([WorkFromHomePermission])
def change_work_from_home(request, pk):
    """``action``: end (with ``end_date``) or remove."""
    _require('work-from-home')
    action = request.data.get('action')
    try:
        if action == 'end':
            period = service.end_period(pk, request.data.get('end_date'), user=request.user)
        elif action == 'remove':
            period = service.remove_period(pk, user=request.user)
        else:
            raise ValidationError({'detail': 'Choose to end or remove the entry.'})
    except LookupError:
        raise NotFound('This entry was not found.')
    _audit(request, f'Work From Home {period.pk} {"ended" if action == "end" else "removed"}', _details(period))
    return Response(service.overview(user=request.user, can_edit=True))
