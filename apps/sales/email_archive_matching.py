"""Email-to-opportunity matching for the review screen and human-confirmed links.

``exact_matches``/``require_pilot`` remain for the opt-in local archive pilot.
"""
import re

from django.conf import settings
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import NotFound

from .email_client_resolution import require_reviewed_customer_name
from .email_customer_matching import NAME_FIELDS, normalize_customer_name
from .email_opportunity_evidence import read_saved_email_review
from .email_permissions import (
    require_email_opportunity_access, visible_email_clients, visible_email_intakes,
    visible_email_opportunities,
)
from .mailbox_opportunities import EmailReviewConflict
from .models import Client, Deal, OpportunityAuditEvent
from .opportunity_workspace import require_access
from .saved_email_analysis import analyze_saved_email


def require_pilot(intake):
    if (not getattr(settings, 'SALES_TEST_ARCHIVE_FILES_ENABLED', False)
            or settings.ENVIRONMENT not in {'development', 'local', 'testing', 'test'}
            or intake.mailbox_connection_id
            or not re.fullmatch(r'onedrive-test:[a-f0-9]{64}', intake.source_message_id)
            or 'RADAI-TEST' not in intake.subject.upper()):
        raise NotFound('Local test archive matching is unavailable.')


def exact_matches(intake, request):
    """Only explicit sourced company names and tender references may match."""
    require_pilot(intake)
    require_email_opportunity_access(request.user)
    context = {'email_ai_skip': True}
    snapshot = analyze_saved_email(intake, request=request, context=context)
    name = snapshot.get('organization_name') if snapshot.get('detection_version') == 2 else snapshot.get('customer_name')
    try:
        require_reviewed_customer_name({'new_client': {'company_name': name}}, snapshot)
    except serializers.ValidationError:
        return [], context
    reference = snapshot.get('tender_reference')
    evidence = snapshot.get('evidence', {})
    if (not isinstance(reference, str) or not reference.strip() or len(reference) > 120
            or not re.search(r'\d', reference) or not evidence.get('tender_reference')
            or not snapshot.get('field_sources', {}).get('tender_reference')):
        return [], context
    normalized = normalize_customer_name(name)
    clients = []
    for row in Client.objects.values('pk', *NAME_FIELDS).iterator(chunk_size=500):
        if any(normalize_customer_name(row[field]) == normalized for field in NAME_FIELDS):
            clients.append(row['pk'])
            if len(clients) > 1:
                return [], context
    if len(clients) != 1 or not visible_email_clients(request.user).filter(pk=clients[0]).exists():
        return [], context
    # Mutable manual references are candidates for human review, never automatic authority.
    matches = list(visible_email_opportunities(request.user).filter(
        client_id=clients[0], client_reference__iexact=reference.strip(),
    ).order_by('pk')[:2])
    return matches, context


def email_matches(intake, request):
    """Candidates for any saved email (certain and possible), for the review screen."""
    from .email_opportunity_matching import facts_from_intake, match_email, serialize_candidates
    require_email_opportunity_access(request.user)
    context = {'email_ai_skip': True}
    snapshot = analyze_saved_email(intake, request=request, context=context)
    result = match_email(facts_from_intake(intake, snapshot))
    visible = visible_email_opportunities(request.user).filter(
        pk__in=[candidate.deal.pk for candidate in result['matches']],
    ).values_list('pk', flat=True)
    return serialize_candidates(result, visible)


def link_reviewed_match(intake, request):
    """A person links a saved email to one listed candidate (certain or possible)."""
    from .email_opportunity_matching import facts_from_intake, link_intake, match_email
    require_email_opportunity_access(request.user)
    target_id = serializers.UUIDField().run_validation(request.data.get('opportunity'))
    from .email_classification_review import classification_review_evidence, require_classification_review
    classification = require_classification_review(request.data)
    with transaction.atomic():
        locked = visible_email_intakes(request.user).select_for_update().get(pk=intake.pk)
        if locked.opportunity_id:
            if locked.opportunity_id != target_id:
                raise EmailReviewConflict('This email is already linked to another opportunity.')
            opportunity = visible_email_opportunities(request.user).filter(pk=target_id).first()
            if opportunity is None:
                raise NotFound('The opportunity is unavailable.')
            require_access(request.user, opportunity, 'create', 'update')
            if not visible_email_clients(request.user).filter(pk=opportunity.client_id).exists():
                raise NotFound('The linked client is unavailable.')
            previous = OpportunityAuditEvent.objects.filter(
                opportunity=opportunity, actor=request.user, event_type='opportunity_linked_from_email',
                data__source_email_intake_id=str(locked.pk),
            ).first()
            if not previous or previous.data.get('reviewed_classification', {}).get('code') != classification:
                raise EmailReviewConflict('This email already has a different reviewed link.')
            return locked
        if locked.status not in {'received', 'under_review'}:
            raise EmailReviewConflict('This email cannot be linked in its current state.')
        # Serialize canonical directory/reference writes during match revalidation.
        # Do not call a model or perform storage I/O while holding these locks.
        from django.db import connection
        if connection.vendor == 'postgresql':
            with connection.cursor() as cursor:
                for model in (Client, Deal):
                    cursor.execute(
                        f'LOCK TABLE {connection.ops.quote_name(model._meta.db_table)} IN SHARE ROW EXCLUSIVE MODE')
        context = {'email_ai_skip': True}
        detected = analyze_saved_email(locked, request=request, context=context)
        result = match_email(facts_from_intake(locked, detected))
        candidate = next((row for row in result['matches'] if row.deal.pk == target_id), None)
        if candidate is None:
            raise EmailReviewConflict('This opportunity is no longer a match for the email. Review the email again.')
        if not visible_email_opportunities(request.user).filter(pk=target_id).exists():
            raise NotFound('The opportunity is unavailable.')
        if not request.data.get('source_token'):
            raise serializers.ValidationError({'source_token': 'Reload the email before linking.'})
        snapshot = read_saved_email_review(
            request.data['source_token'], locked, request.user,
            context['_saved_email_source_hashes'][str(locked.pk)],
        )
        require_access(request.user, candidate.deal, 'create', 'update')
        return link_intake(
            locked, candidate, actor=request.user, method='reviewed_match',
            classification=classification_review_evidence(classification, request.user), snapshot=snapshot,
        )
