"""Joiners and leavers on a payroll run: review, then add the amounts to the draft."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError
from rest_framework.generics import get_object_or_404
from rest_framework.response import Response

from .catalog import Status
from .config import ADJUSTMENT_WRITE_ROLE_CODES
from .models import PayrollRun
from .pay_option_views import ReadOrWritePermission, _audit
from .services import joiners_leavers as service
from .services.run_generator import GenerationError
from .views import _user_has_any_role


@api_view(['GET', 'POST'])
@permission_classes([ReadOrWritePermission])
def joiners_leavers(request, pk):
    run = get_object_or_404(PayrollRun, pk=pk)
    if request.method == 'POST':
        chosen = {service.KEY: request.data.get('employee_nos') or [],
                  service.MISSED: request.data.get('missed_pay_nos') or []}
        if not all(isinstance(codes, list) for codes in chosen.values()):
            raise ValidationError({'detail': 'Select at least one person.'})
        if not any(chosen.values()) and not request.data.get('rebuild'):
            raise ValidationError({'detail': 'Select at least one person.'})
        if run.status != Status.DRAFT:
            return Response({'error': 'Only a draft can be changed.'}, status=409)
        try:
            result = service.add_to_payslips(run, chosen, user=request.user)
        except GenerationError as exc:
            return Response({'error': str(exc)}, status=409)
        _audit(request, f'Joiners & leavers → payroll {run.cycle_code}', result)
        run.refresh_from_db()
    return Response({**service.review(run), 'can_send': run.status == Status.DRAFT and _user_has_any_role(
        request.user, ADJUSTMENT_WRITE_ROLE_CODES)})
