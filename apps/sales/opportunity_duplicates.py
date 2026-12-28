"""Deterministic possible-duplicate check before a VF number is issued (no AI).

Kinds, in the order they are shown:
- ``exact_open``: same client and same tender reference, not lost / no-bid /
  cancelled (an awarded or converted match is the same tender already won).
  Registration continues only with a stated reason.
- ``retender_candidate``: same client and reference, closed as lost / no-bid /
  cancelled. Registration may link it as a re-tender.
- ``related_other_client``: same reference under another client (for example
  two EPC contractors bidding the same end project). Information only.
- ``similar_name``: same client, near-identical name, open or recent. Information only.
"""

import re
from datetime import timedelta
from difflib import SequenceMatcher

from django.db.models import Q, Value
from django.db.models.functions import Lower, Replace
from django.utils import timezone
from rest_framework.exceptions import APIException

from .decision_terminology import decision_text
from .models import DEAL_STAGES, Deal

RETENDER_STAGES = frozenset({'lost', 'no_bid', 'cancelled'})
CLOSED_STAGES = RETENDER_STAGES | {'awarded', 'converted'}
KIND_ORDER = ('exact_open', 'retender_candidate', 'related_other_client', 'similar_name')
NAME_SIMILARITY = 0.85
NAME_WINDOW_DAYS = 365
MIN_NAME_LENGTH = 6
MIN_OVERRIDE_REASON = 10
MAX_OVERRIDE_REASON = 500
MAX_MATCHES = 10
_CANDIDATE_LIMIT = 500


def normalize_reference(value):
    """``RFQ-123/2026`` and ``rfq 123 2026`` are the same reference.

    A reference without a digit is not a tender identity (matches the existing
    email rule in ``prevent_duplicate_tender``) and returns ''.
    """
    text = re.sub(r'[^a-z0-9]', '', str(value or '').casefold())
    return text if re.search(r'\d', text) else ''


def normalize_name(value):
    return ' '.join(re.findall(r'[a-z0-9]+', str(value or '').casefold()))


_SEPARATORS = (' ', '\t', '-', '/', '\\', '.', '_', ':', '#', ',', '(', ')', '\u2013', '\u2014')


def _compact_reference():
    """Stored reference without common separators, in SQL (portable Lower/Replace)."""
    expression = Lower('client_reference')
    for char in _SEPARATORS:
        expression = Replace(expression, Value(char), Value(''))
    return expression


def deals_with_reference(reference, queryset=None):
    """Live deals whose stored reference normalizes to ``reference``.

    The database narrows by the longest digit run of the separator-free text;
    the exact normalized comparison is done here.
    """
    reference = normalize_reference(reference)
    if not reference:
        return []
    digits = max(re.findall(r'\d+', reference), key=len)
    queryset = Deal.objects.all() if queryset is None else queryset
    rows = queryset.filter(is_deleted=False).exclude(client_reference='').annotate(
        _compact_reference=_compact_reference(),
    ).filter(_compact_reference__contains=digits).order_by('-created_at')
    return [deal for deal in rows[:_CANDIDATE_LIMIT] if normalize_reference(deal.client_reference) == reference]


def find_possible_duplicates(*, client, client_reference='', deal_name='', exclude_pk=None):
    """Return ``[(kind, deal), ...]`` ordered by ``KIND_ORDER``, newest first, at most ``MAX_MATCHES``."""
    base = Deal.objects.filter(is_deleted=False).select_related('client', 'owner')
    if exclude_pk:
        base = base.exclude(pk=exclude_pk)
    client_pk = getattr(client, 'pk', client)
    found = {}
    reference = normalize_reference(client_reference)
    for deal in deals_with_reference(reference, base):
        if client_pk and deal.client_id == client_pk:
            kind = 'retender_candidate' if deal.stage in RETENDER_STAGES else 'exact_open'
        else:
            kind = 'related_other_client'
        found[deal.pk] = (kind, deal)

    name = normalize_name(deal_name)
    if client_pk and len(name) >= MIN_NAME_LENGTH:
        since = timezone.now() - timedelta(days=NAME_WINDOW_DAYS)
        recent = base.filter(client_id=client_pk).filter(
            Q(created_at__gte=since) | ~Q(stage__in=CLOSED_STAGES),
        ).exclude(pk__in=list(found)).order_by('-created_at')
        for deal in recent[:_CANDIDATE_LIMIT]:
            other = normalize_name(deal.deal_name)
            if other and SequenceMatcher(None, name, other).ratio() >= NAME_SIMILARITY:
                found[deal.pk] = ('similar_name', deal)

    ordered = sorted(found.values(), key=lambda item: (
        KIND_ORDER.index(item[0]), -item[1].created_at.timestamp(),
    ))
    return ordered[:MAX_MATCHES]


def serialize_matches(matches, visible_ids=()):
    """Identifying fields only. Value and documents stay behind normal access
    (``can_open`` says whether this user may open the record)."""
    visible = set(visible_ids)
    rows = []
    for kind, deal in matches:
        owner = deal.owner
        rows.append({
            'id': str(deal.pk),
            'kind': kind,
            'deal_code': deal.deal_code,
            'deal_name': deal.deal_name,
            'client_name': deal.client.company_name if deal.client_id else '',
            'client_reference': deal.client_reference,
            'stage': deal.stage,
            'stage_display': decision_text(DEAL_STAGES.get(deal.stage, {}).get('name', deal.stage)),
            'owner_name': (owner.get_full_name() or owner.username) if owner else '',
            'open_date': deal.open_date.isoformat() if deal.open_date else None,
            'can_open': deal.pk in visible,
        })
    return rows


class OpportunityMayExist(APIException):
    status_code = 409
    default_code = 'opportunity_may_exist'
    default_detail = ('An opportunity for this client and tender reference may already exist. '
                      'Open it, or confirm this is a different opportunity and give a reason.')

    def __init__(self, matches):
        self.matches = matches
        super().__init__()


def check_registration(*, client, client_reference, deal_name, override_reason):
    """Run under the VF sequence lock so concurrent registrations see each other.

    Returns the audit fragment for an accepted override, else ``{}``.
    """
    matches = find_possible_duplicates(client=client, client_reference=client_reference, deal_name=deal_name)
    blocking = [deal for kind, deal in matches if kind == 'exact_open']
    if not blocking:
        return {}
    reason = (override_reason or '').strip()
    if len(reason) < MIN_OVERRIDE_REASON:
        raise OpportunityMayExist(matches)
    return {'duplicate_override': {
        'reason': reason[:MAX_OVERRIDE_REASON],
        'matched': [deal.deal_code for deal in blocking],
    }}
