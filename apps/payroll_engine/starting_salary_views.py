"""Starting salary in Onboarding. Behind the Payroll module, so only people who may see salaries reach it."""
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import NotFound
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .pay_option_views import _audit
from .services import starting_salary as service


class SalaryViewPermission(IsAuthenticated):
    message = 'Only people who can open Payroll can see salaries.'

    def has_permission(self, request, view):
        return super().has_permission(request, view) and service.can_view(request.user)


@api_view(['GET'])
@permission_classes([SalaryViewPermission])
def starting_salary_form(request):
    """What the Add employee form needs, before the person exists."""
    return Response(service.form(request.user))


@api_view(['GET', 'POST'])
@permission_classes([SalaryViewPermission])
def starting_salary(request, user_id):
    try:
        if request.method == 'POST':
            service.require_edit(request.user)
            person = service.save(user_id, service.clean(request.data), user=request.user)
            # The audit log says who and when, never the amounts.
            _audit(request, f'Starting salary {person.employee_no}', {'employee_id': str(person.pk)})
        return Response(service.describe(user_id, user=request.user))
    except LookupError:
        raise NotFound('This employee was not found.')
