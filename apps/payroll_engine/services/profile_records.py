"""What payroll reads from the employee's own profile (/profile), so nothing is typed twice."""
from __future__ import annotations

from django.db.models import Q
from django.utils import timezone

CERTIFICATE_DOCUMENTS = ('degree', 'certificate')


def _documents(user_ids, types):
    from apps.rbac.models import ProfileDocument
    today = timezone.localdate()
    return ProfileDocument.objects.filter(
        Q(expiry_date=None) | Q(expiry_date__gte=today), user_profile__user_id__in=user_ids,
        document_type__in=types, is_active=True, verification_status__in=('pending', 'verified'))


def certificate_status(user_ids) -> dict:
    """{user id: 'verified', 'waiting' or 'listed'}. 'listed' is named in the Career Profile without a file."""
    from apps.rbac.models import EngineerProfile
    user_ids = [pk for pk in user_ids if pk]
    today = timezone.localdate().isoformat()
    status = {}
    for user_id, certificates in EngineerProfile.objects.filter(
            user_profile__user_id__in=user_ids).values_list('user_profile__user_id', 'certifications'):
        if any(isinstance(c, dict) and c.get('name') and (not c.get('expiry_date') or str(c['expiry_date']) >= today)
               for c in certificates or []):
            status[user_id] = 'listed'
    for user_id, check in _documents(user_ids, CERTIFICATE_DOCUMENTS).values_list(
            'user_profile__user_id', 'verification_status'):
        if status.get(user_id) != 'verified':
            status[user_id] = 'verified' if check == 'verified' else 'waiting'
    return status


def emirates_ids(user_ids) -> dict:
    """{user id: number} from Emirates ID documents that HR has verified."""
    return dict(_documents([pk for pk in user_ids if pk], ('emirates_id',)).filter(
        verification_status='verified').exclude(document_number='').order_by('verified_at').values_list(
        'user_profile__user_id', 'document_number'))
