"""Read-only relationship views of a client, assembled from what RADAI already records on the
client's opportunities. Nothing here writes to the client master record:

- `detected_contacts`: recipients the sales letters found in the correspondence that are not yet a
  contact of the client, offered for a user to add (contact extraction: "Never update client master
  records ... automatically").
- `client_timeline`: the business events of the client's opportunities (letters, decisions,
  proposal revisions, award), from the append-only opportunity audit trail.

Only opportunities the actor can see are read.
"""
from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.validators import validate_email

from .bid_preparation import visible_deals
from .letter_extraction import recipient_present
from .models import OpportunityAuditEvent, SalesLetter

TIMELINE_LIMIT = 100

# Business events shown on the client's Activity tab; file uploads, classification runs and
# draft edits stay on the opportunity's own audit trail.
TIMELINE_EVENTS = {
    'opportunity_created': 'Opportunity registered',
    'opportunity_created_from_email': 'Opportunity created from an email',
    'opportunity_linked_from_email': 'Email linked to the opportunity',
    'qualification_submitted': 'Qualification submitted',
    'bid_decision': 'Bid decision recorded',
    'ceo_gate_decision': 'CEO gate decision recorded',
    'letter_generated': 'Letter prepared',
    'letter_sent': 'Letter sent',
    'letter_attached': 'Letter filed in the correspondence folder',
    'technical_proposal_workspace_generated': 'Technical Proposal version generated',
    'proposal_review_submit': 'Proposal review submitted',
    'proposal_revision_created': 'Proposal revision created',
    'proposal_revision_approved': 'Proposal revision approved',
    'proposal_revision_issued': 'Proposal revision issued',
    'negotiation_entered': 'Negotiation started',
    'award_submitted': 'Award submitted',
    'award_approved': 'Award approved',
    'award_rejected': 'Award rejected',
    'opportunity_closed': 'Opportunity closed',
    'handover_submitted': 'Handover submitted',
    'handover_approved': 'Handover approved',
    'handover_returned': 'Handover returned',
    'project_converted': 'Converted to a project',
}


def _deals(client, actor):
    return visible_deals(actor).filter(client=client)


def _email(value):
    value = str(value or '').strip()
    try:
        validate_email(value)
    except DjangoValidationError:
        return ''
    return value


def detected_contacts(client, actor):
    """Letter recipients of the client's visible opportunities (sent letters first, then the most
    recent) that are not already contacts of the client, matched by email."""
    known = {email.lower() for email in client.contacts.values_list('email', flat=True) if email}
    letters = sorted(
        SalesLetter.objects.filter(opportunity__in=_deals(client, actor)).exclude(status='archived')
        .select_related('opportunity'),
        key=lambda letter: (letter.status == 'sent', letter.generated_at), reverse=True)
    found = {}
    for letter in letters:
        head = (letter.custom_data or {}).get('letterhead') or {}
        email = _email(head.get('recipient_email'))
        if not email or not recipient_present(head) or email.lower() in known or email.lower() in found:
            continue
        name = ' '.join(str(head.get('recipient_name') or '').split())
        first, _, last = name.partition(' ')
        found[email.lower()] = {
            'name': name, 'first_name': first, 'last_name': last, 'email': email,
            'job_title': str(head.get('recipient_title') or '').strip()[:200],
            'company': str(head.get('recipient_company') or '').strip(),
            'source': {'kind': 'letter', 'letter_id': str(letter.pk), 'letter_type': letter.get_letter_type_display(),
                       'status': letter.status, 'date': letter.generated_at,
                       'opportunity_id': str(letter.opportunity_id), 'deal_code': letter.opportunity.deal_code},
        }
    return list(found.values())


def client_timeline(client, actor, limit=TIMELINE_LIMIT):
    """The latest business events of the client's visible opportunities, newest first."""
    events = (OpportunityAuditEvent.objects
              .filter(opportunity__in=_deals(client, actor), event_type__in=TIMELINE_EVENTS)
              .select_related('opportunity', 'actor').order_by('-occurred_at')[:limit])
    return [{
        'id': str(event.pk), 'event_type': event.event_type, 'label': TIMELINE_EVENTS[event.event_type],
        'occurred_at': event.occurred_at, 'detail': event.reason or '',
        'from_stage': event.from_stage, 'to_stage': event.to_stage,
        'opportunity_id': str(event.opportunity_id), 'deal_code': event.opportunity.deal_code,
        'actor_name': (event.actor.get_full_name() or event.actor.username) if event.actor else '',
    } for event in events]
