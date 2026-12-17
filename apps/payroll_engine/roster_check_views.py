"""People to check in Payroll > Employees."""
import logging

from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.response import Response

from .config import EMPLOYEE_WRITE_ROLE_CODES
from .services import roster_check as check
from .views import PayrollAnalyticsViewPermission, PayrollEmployeeWritePermission, _user_has_any_role

logger = logging.getLogger(__name__)


@api_view(['GET'])
@permission_classes([PayrollAnalyticsViewPermission])
def roster_check(request):
    return Response({**check.build(), 'can_decide': _user_has_any_role(request.user, EMPLOYEE_WRITE_ROLE_CODES)})


@api_view(['POST'])
@permission_classes([PayrollEmployeeWritePermission])
def roster_check_decide(request, pk):
    try:
        done = check.decide(pk, request.data.get('action'), user=request.user, reason=request.data.get('reason'),
                            confirm=request.data.get('confirm') is True)
    except LookupError:
        raise NotFound('This employee was not found.')
    except check.RosterCheckError as exc:
        return Response({'error': str(exc), 'code': exc.code}, status=400 if exc.code == 'invalid' else 409)
    try:
        from apps.rbac.utils import create_audit_log
        create_audit_log(user=request.user, action='update', resource_type='PayrollEmployee', resource_id=pk,
                         resource_repr='Payroll people to check', metadata={'decision': done},
                         ip_address=request.META.get('REMOTE_ADDR'), user_agent=request.META.get('HTTP_USER_AGENT', ''))
    except Exception:
        logger.exception('Payroll roster check audit log failed')
    return Response({'done': done})
