"""A project created from a Sales opportunity before award (Create Project → Start from opportunity).

Decision 2026-12-24: from the proposal stage onward, a person may create the enterprise Project from an
opportunity. The project is filled from the opportunity, linked to it (`Deal.pre_award_project`) and to
its Planning project, and marked pre-award. The governed award conversion later adopts this same
project; it still requires the approved award and the accepted handover. When the bid is lost,
closed or No-Go, the pre-award project is set to Cancelled; nothing is deleted.
"""
from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

PRE_AWARD_STAGES = ('proposal', 'negotiation', 'award_pending', 'awarded')
MAX_CANDIDATES = 20


def _visible(actor):
    from .bid_preparation import visible_deals
    return visible_deals(actor).filter(is_deleted=False)


def _prefill(deal):
    from apps.core.project_models import CURRENCY_CHOICES, SCOPE_TYPE_CHOICES

    start = deal.expected_start_date
    months = deal.project_duration_months if deal.project_duration_months and deal.project_duration_months > 0 else None
    # The opportunity holds free text; the project form only accepts its own choices, so other values stay blank.
    scope = deal.scope_type if deal.scope_type in dict(SCOPE_TYPE_CHOICES) else ''
    currency = deal.currency if deal.currency in dict(CURRENCY_CHOICES) else ''
    return {
        'name': deal.deal_name, 'client_name': deal.client.company_name, 'location': deal.location or '',
        'scope_type': scope, 'description': deal.description or '',
        'start_date': start.isoformat() if start else '',
        'end_date': (start + timedelta(days=30 * months)).isoformat() if start and months else '',
        'contract_value': str(deal.estimated_value) if deal.estimated_value is not None else '',
        'currency': currency,
    }


def project_candidates(actor, search=''):
    """Opportunities from the proposal stage onward that have no project yet, with the form prefill."""
    from apps.rbac.action_policy import module_action_allowed

    if not module_action_allowed(actor, 'sales_opportunities', 'read'):
        raise PermissionDenied('Sales opportunity access is required.')
    if not isinstance(search, str) or len(search) > 200:
        raise ValidationError({'search': 'Use search text up to 200 characters.'})
    query = _visible(actor).filter(stage__in=PRE_AWARD_STAGES, converted_project__isnull=True,
                                   pre_award_project__isnull=True).select_related('client')
    if search.strip():
        from django.db.models import Q
        term = search.strip()
        query = query.filter(Q(deal_name__icontains=term) | Q(deal_code__icontains=term)
                             | Q(client__company_name__icontains=term))
    rows = list(query.order_by('-updated_at', 'pk')[:MAX_CANDIDATES + 1])
    return {'results': [{'id': str(deal.pk), 'code': deal.deal_code, 'label': deal.deal_name, 'stage': deal.stage,
                         'stage_label': deal.get_stage_display(),
                         'client': {'id': str(deal.client_id), 'label': deal.client.company_name},
                         'prefill': _prefill(deal)} for deal in rows[:MAX_CANDIDATES]],
            'has_more': len(rows) > MAX_CANDIDATES}


def _history(project, entry):
    custom = dict(project.custom_fields or {})
    custom['sales_link_history'] = [*(custom.get('sales_link_history') or []), entry][-20:]
    return custom


def link_new_project(project, deal_id, actor):
    """Link a just-created project to its opportunity, in the caller's transaction."""
    from apps.rbac.action_policy import module_action_allowed

    from .bid_preparation import link_enterprise_project
    from .models import Deal
    from .workflow import _audit

    if not module_action_allowed(actor, 'sales_opportunities', 'update'):
        raise PermissionDenied('Sales opportunity update access is required to create a project from it.')
    if not _visible(actor).filter(pk=deal_id).exists():
        raise NotFound('This opportunity is unavailable.')
    deal = Deal.objects.select_for_update().select_related('client').get(pk=deal_id)
    if deal.stage not in PRE_AWARD_STAGES:
        raise ValidationError({'source_opportunity_id': 'Only an opportunity from the proposal stage onward can start a project.'})
    if deal.converted_project_id or deal.pre_award_project_id:
        raise ValidationError({'source_opportunity_id': 'This opportunity already has a project.'})
    if project.client_id and project.client_id != deal.client_id:
        raise ValidationError({'client_id': "The project client must be the opportunity's client."})
    from apps.core.shared_record_targets import validate_project_client
    validate_project_client(project, deal.client)   # same organization rule as the client selector
    project.client = deal.client
    if not project.client_name:
        project.client_name = deal.client.company_name
    project.custom_fields = _history(project, {'event': 'created_from_opportunity', 'at': timezone.now().isoformat(),
                                               'by': getattr(actor, 'pk', None), 'stage': deal.stage})
    project.custom_fields.update({'source_opportunity_id': str(deal.pk), 'source_opportunity_code': deal.deal_code,
                                  'award_state': 'pre_award'})
    project.save(update_fields=['client', 'client_name', 'custom_fields', 'updated_at'])
    deal.pre_award_project = project
    deal.save(update_fields=['pre_award_project', 'updated_at'])
    planning = link_enterprise_project(deal, project, actor)
    _audit(deal, actor, 'project_created_pre_award', from_stage=deal.stage, to_stage=deal.stage, data={
        'project_id': project.pk, 'project_code': project.code,
        'planning_project_id': planning.pk if planning else None})
    return deal


def cancel_pre_award_project(deal, actor, reason=''):
    """The bid is lost, closed or No-Go: its pre-award project becomes Cancelled (never deleted)."""
    from apps.core.project_models import Project

    from .workflow import _audit

    if not deal.pre_award_project_id or deal.converted_project_id:
        return None
    project = Project.objects.select_for_update().filter(pk=deal.pre_award_project_id, is_deleted=False).first()
    if project is None or project.status in ('cancelled', 'completed'):
        return None
    previous = project.status
    project.status = 'cancelled'
    project.custom_fields = _history(project, {'event': 'cancelled_with_opportunity', 'at': timezone.now().isoformat(),
                                               'by': getattr(actor, 'pk', None), 'opportunity_stage': deal.stage,
                                               'previous_status': previous, 'reason': str(reason or '')[:500]})
    project.custom_fields['award_state'] = 'bid_closed'
    project.save(update_fields=['status', 'custom_fields', 'updated_at'])
    _audit(deal, actor, 'pre_award_project_cancelled', to_stage=deal.stage, reason=str(reason or ''),
           data={'project_id': project.pk, 'project_code': project.code, 'previous_status': previous})
    return project


@transaction.atomic
def adopt_pre_award_project(opportunity):
    """The project the award conversion should adopt, locked; None when there is none."""
    from apps.core.project_models import Project

    if not opportunity.pre_award_project_id:
        return None
    return Project.objects.select_for_update().filter(pk=opportunity.pre_award_project_id, is_deleted=False).first()
