"""Super administrator endpoint for opening a new annual leave year."""
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from apps.rbac.hr_access_review import is_super_admin

from .services import leave_year_opening as opening


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def leave_year(request):
    """GET previews the new year's carry forward; POST applies it."""
    if not is_super_admin(request.user):
        raise PermissionDenied('Only a super administrator can open a new leave year.')
    source = request.data if request.method == 'POST' else request.query_params
    try:
        year = int(source.get('year') or opening.default_year())
    except (TypeError, ValueError):
        return Response({'error': 'Year must be a number.'}, status=status.HTTP_400_BAD_REQUEST)
    options = {
        'mode': source.get('mode') or opening.CARRY,
        'replace': str(source.get('replace', '')).lower() in ('true', '1'),
        'employee_code': source.get('employee_code') or None,
    }
    try:
        if request.method == 'GET':
            return Response(opening.preview(year, **options))
        return Response(opening.open_year(year, request.user, ip_address=request.META.get('REMOTE_ADDR'), **options))
    except opening.LeaveYearError as exc:
        return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
