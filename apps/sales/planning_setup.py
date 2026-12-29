"""Tender-to-Planning setup and the BL0-BID bid plan snapshot (DEC-TP-002 Phase 2).

When a generation records a new tender scope on an opportunity with a Go decision, a durable
`PlanningSetupJob` is committed with it. A worker then, with the requester's own permissions:

1. creates and connects the opportunity's Planning project (`bid_preparation.connect_from_tender_scope`),
   unless a project is already connected by hand, which is never touched;
2. copies the scope's primary tender documents into it (at most MAX_FILES), each queued for
   Planning's own parser. Later scopes add only files not copied before.

Planning's Analyze/Generate (WBS, activities, deliverables, schedule) stays with the planner: it
needs the project's AI connection, which an administrator enables. Until a planner starts a schedule,
each proposal build (and this setup, for the build that recorded the scope) adds the proposal's work
schedule as a draft version (`push_proposal_schedule`): never a master schedule or a baseline.

At submission, `record_bid_plan_snapshot` stores the connected plan's current schedule version as
an immutable Sales-side BL0-BID record. It is not a Planning baseline.
"""
from __future__ import annotations

import hashlib
import json
import logging
import mimetypes
import re
import uuid
from datetime import timedelta
from decimal import Decimal

from django.core.files.base import ContentFile
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

logger = logging.getLogger(__name__)

LEASE_SECONDS = 1800
MAX_ATTEMPTS = 3
MAX_FILES = 200
MAX_FILE_BYTES = 60 * 1024 * 1024
GO_DECISIONS = {'bid', 'conditional_bid'}
ACTIVE_STAGES = {'proposal', 'negotiation'}
TENDER_FOLDERS = {'tender', 'correspondence'}
# Schedule and deliverable lists are primary planning inputs too; a schedule of fees/rates is pricing.
PLANNING_INPUT = re.compile(r'deliverable|\bmdr\b|\beddr\b|document register|milestone|timeline|'
                            r'(?<!of )\bschedule\b(?!\s+of\s+(?:fees|rates|prices))', re.I)
# Pricing is never copied to Planning (DEC-TP-002 item 3), even inside an RFT folder:
# "PricingSchedule_Th-F.pdf", "Unpriced SoF.docx", "Schedule of Rates.xlsx".
PRICING = re.compile(r'pric(?:e|es|ed|ing)|\bfees?\b|schedule[\s_-]*of[\s_-]*rates|(?<![a-z])sof(?![a-z])', re.I)
CATEGORIES = (('mdr', re.compile(r'\bmdr\b|master deliverable', re.I)),
              ('eddr', re.compile(r'\beddr\b|deliverable|document register', re.I)),
              ('schedule_requirements', re.compile(r'schedule|milestone|timeline', re.I)),
              ('sow', re.compile(r'scope of work|\bsow\b|terms of reference|\btor\b', re.I)))


def tender_duration_months(scope):
    from proposal_engine.quality import duration_months

    period = scope.content.get('completion_period') or {}
    months = duration_months(period.get('text'))
    if months is None and not period.get('text') and period.get('days'):
        months = duration_months(f"{period['days']} days")  # legacy tender snapshots
    if months is None or not Decimal(0) < months < Decimal(10000):
        raise ValidationError({'duration_months': 'Resolve the governing tender completion period first.'})
    return months


@transaction.atomic
def reconcile_unused_planning_basis(row, scope):
    """Correct an automatically created workspace before any dependent planning records exist."""
    from apps.planning_intelligence.models import PlanningProject
    from apps.planning_intelligence.intelligence_models import ScheduleBasis

    from .bid_preparation import AUTOMATIC_ORIGINS
    from .models import BidPreparation, QuoteBidPlanSnapshot

    row = BidPreparation.objects.select_for_update().get(pk=row.pk)
    project = PlanningProject.objects.select_for_update().get(pk=row.planning_project_id)
    months = tender_duration_months(scope)
    if project.duration_months == months:
        return
    if ((row.source_basis or {}).get('origin') not in AUTOMATIC_ORIGINS
            or project.planned_end_date or project.master_schedule_version_id
            or _planner_schedule_exists(project)   # a proposal draft does not fix the duration
            or ScheduleBasis.objects.filter(project=project, is_deleted=False).exists()
            or QuoteBidPlanSnapshot.objects.filter(planning_project_id=project.pk).exists()):
        raise ValidationError({'duration_months': 'The connected plan requires a new schedule revision on the governing tender duration.'})
    previous = str(project.duration_months)
    project.duration_months = months
    project.save(update_fields=['duration_months', 'updated_at'])
    row.source_basis = {**row.source_basis, 'previous_duration_months': previous,
                        'duration_months': str(months), 'duration_basis': 'tender_completion_period',
                        'tender_scope_id': str(scope.pk), 'tender_scope_version': scope.version,
                        'scope_hash': scope.scope_hash}
    row.save(update_fields=['source_basis'])


# --- queueing -------------------------------------------------------------------------------

def queue_setup(quote, actor, scope):
    """Commit a setup job for a newly recorded scope (inside the caller's transaction), or None."""
    from .bid_preparation import AUTOMATIC_ORIGINS
    from .models import BidPreparation, PlanningSetupJob

    deal = quote.deal
    if deal.bid_decision not in GO_DECISIONS or deal.stage not in ACTIVE_STAGES:
        return None
    row = BidPreparation.objects.filter(opportunity=deal).first()
    if row is not None and (row.source_basis or {}).get('origin') not in AUTOMATIC_ORIGINS:
        return None   # connected by hand: the reviewer's plan is never changed automatically
    job = PlanningSetupJob.objects.create(quote=quote, tender_scope=scope, requested_by=actor)
    transaction.on_commit(lambda: _dispatch(job.pk))
    return job


def _dispatch(job_id):
    try:
        from .tasks import setup_planning_from_tender
        setup_planning_from_tender.delay(str(job_id))
    except Exception:
        pass   # the durable row stays due; the Beat dispatcher retries


def due_setup_ids(limit=20):
    from .models import PlanningSetupJob

    now = timezone.now()
    return list(PlanningSetupJob.objects.filter(status__in=('queued', 'running'))
                .exclude(lease_until__gt=now).order_by('created_at').values_list('pk', flat=True)[:limit])


# --- worker ---------------------------------------------------------------------------------

def _claim(job_id):
    from .models import PlanningSetupJob

    now = timezone.now()
    with transaction.atomic():
        job = PlanningSetupJob.objects.select_for_update().filter(pk=job_id).first()
        if job is None or job.status not in ('queued', 'running') or (job.lease_until and job.lease_until > now):
            return None
        if job.attempts >= MAX_ATTEMPTS:
            job.status, job.error_code = 'failed', 'attempts_exhausted'
            job.lease_token = job.lease_until = None
            job.save(update_fields=['status', 'error_code', 'lease_token', 'lease_until', 'updated_at'])
            return None
        job.status, job.attempts = 'running', job.attempts + 1
        job.lease_token, job.lease_until = uuid.uuid4(), now + timedelta(seconds=LEASE_SECONDS)
        job.save(update_fields=['status', 'attempts', 'lease_token', 'lease_until', 'updated_at'])
        return job


def _finish(job, status, error_code='', **summary):
    from .models import PlanningSetupJob

    merged = {**(PlanningSetupJob.objects.get(pk=job.pk).summary or {}), **summary}
    PlanningSetupJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
        status=status, error_code=error_code, summary=merged, lease_token=None, lease_until=None,
        updated_at=timezone.now())
    return {'processed': True, 'status': status, 'error_code': error_code}


def _detail(error):
    detail = getattr(error, 'detail', None) or str(error)
    return json.dumps(detail, default=str)[:500] if not isinstance(detail, str) else detail[:500]


def run_setup(job_id):
    """Claim and run one setup job. Safe to call repeatedly (lease, idempotent connection and copies)."""
    from .bid_preparation import AUTOMATIC_ORIGINS, PreparationConflict, _adapter, connect_from_tender_scope
    from .models import BidPreparation, Quote

    job = _claim(job_id)
    if job is None:
        return {'processed': False}
    actor = job.requested_by
    try:
        quote = Quote.objects.select_related('deal__client').get(pk=job.quote_id)
        deal, scope = quote.deal, job.tender_scope
        latest = quote.tender_scopes.order_by('-version').first()
        if latest is not None and latest.pk != scope.pk:
            return _finish(job, 'skipped', 'superseded', message='A newer tender scope is being set up.')
        row = BidPreparation.objects.filter(opportunity=deal).first()
        created = row is None
        if created:
            row = connect_from_tender_scope(deal.pk, actor, scope)
        elif (row.source_basis or {}).get('origin') not in AUTOMATIC_ORIGINS:
            return _finish(job, 'skipped', 'manually_connected',
                           message='A Planning project was connected by hand; it is not changed automatically.')
        project = _adapter().require_project(actor, deal, row.planning_project_id, write=True)
        reconcile_unused_planning_basis(row, scope)
        summary = {'planning_project_id': str(project.pk), 'planning_project_name': project.name,
                   'created': created, 'next_step': 'Run Analyze and Generate in the Planning project.'}
        copied, skipped = _copy_files(job, actor, deal, project, scope)
        return _finish(job, 'succeeded', **summary, copied_count=copied, skipped=skipped,
                       proposal_schedule=_push_latest_proposal_schedule(quote, actor))
    except (PermissionDenied, NotFound) as error:
        return _finish(job, 'skipped', 'not_permitted', message=_detail(error))
    except PreparationConflict as error:
        return _finish(job, 'skipped', 'already_connected', message=_detail(error))
    except ValidationError as error:
        code = 'duration_unknown' if 'duration_months' in (getattr(error, 'detail', None) or {}) else 'not_eligible'
        return _finish(job, 'skipped', code, message=_detail(error))
    except Exception:
        logger.exception('Planning setup %s failed', job.pk)
        # Leave the lease to expire; the dispatcher retries until MAX_ATTEMPTS.
        from .models import PlanningSetupJob
        PlanningSetupJob.objects.filter(pk=job.pk, lease_token=job.lease_token).update(
            error_code='setup_failed', lease_until=timezone.now(), updated_at=timezone.now())
        return {'processed': True, 'status': 'retry'}


# --- tender files ---------------------------------------------------------------------------

def is_primary_tender_file(upload):
    from .technical_proposal_authoring import TENDER_SOURCE

    if upload.folder_key not in TENDER_FOLDERS:
        return False
    text = f'{upload.source_path or ""} {upload.name}'
    if PRICING.search(text):
        return False
    return bool(TENDER_SOURCE.search(text) or PLANNING_INPUT.search(text))


def planning_category(name):
    return next((category for category, pattern in CATEGORIES if pattern.search(name)), 'other')


def primary_tender_uploads(scope):
    from .models import OpportunityWorkspaceUpload

    ids = [key[len('upload:'):] for key in scope.source_keys if key.startswith('upload:')]
    rows = OpportunityWorkspaceUpload.objects.filter(pk__in=ids, status='ready').order_by('created_at', 'pk')
    return [row for row in rows if is_primary_tender_file(row)]


def _copied_hashes(deal):
    """sha256 of every tender file already copied into this opportunity's Planning project."""
    from .models import PlanningSetupJob

    copied = set()
    for summary in PlanningSetupJob.objects.filter(quote__deal=deal).values_list('summary', flat=True):
        copied |= {item.get('identity') for item in (summary or {}).get('copied') or [] if item.get('identity')}
    return copied


def _identity(upload):
    return upload.sha256 or f'upload:{upload.pk}'


def _copy_files(job, actor, deal, project, scope):
    """Copy new primary tender files into the Planning project; each copy is recorded as it is made."""
    from apps.planning_intelligence.models import PlanningFile
    from apps.planning_intelligence.services.audit import record_event

    from .models import PlanningSetupJob
    from .private_attachments import download_private_file

    done = _copied_hashes(deal)
    copied, skipped = 0, []
    for upload in primary_tender_uploads(scope):
        if _identity(upload) in done:
            continue
        if len(done) >= MAX_FILES:   # copies of earlier scopes count towards the limit
            skipped.append({'name': upload.name, 'reason': 'file_limit'})
            continue
        if upload.provider != 'radai':
            skipped.append({'name': upload.name, 'reason': 'remote_file'})
            continue
        if (upload.size or 0) > MAX_FILE_BYTES:
            skipped.append({'name': upload.name, 'reason': 'too_large'})
            continue
        handle, name = download_private_file(deal, actor, upload.folder_key, f'radai-{upload.pk}')
        with handle:
            data = handle.read()
        with transaction.atomic():
            planning_file = PlanningFile.objects.create(
                project=project, category=planning_category(f'{upload.source_path or ""} {upload.name}'),
                file=ContentFile(data, name=name), original_filename=name,
                content_type=mimetypes.guess_type(name)[0] or '', size_bytes=len(data),
                uploaded_by=actor, parse_status='pending')
            record_event(project=project, actor=actor, action='file.uploaded', entity=planning_file,
                         after={'filename': name, 'category': planning_file.category,
                                'origin': 'sales_tender_scope', 'tender_scope_version': scope.version})
            locked = PlanningSetupJob.objects.select_for_update().get(pk=job.pk)
            entry = {'source_key': f'upload:{upload.pk}', 'name': name, 'identity': _identity(upload),
                     'planning_file_id': str(planning_file.pk), 'category': planning_file.category}
            locked.summary = {**(locked.summary or {}), 'copied': [*(locked.summary or {}).get('copied', []), entry]}
            locked.save(update_fields=['summary', 'updated_at'])
            transaction.on_commit(lambda file_id=planning_file.pk: _parse(file_id))
        done.add(_identity(upload))
        copied += 1
    return copied, skipped


def _parse(file_id):
    from apps.planning_intelligence.tasks import parse_uploaded_planning_file

    try:
        parse_uploaded_planning_file.delay(file_id)
    except Exception:   # the same inline fallback as a Planning upload
        try:
            parse_uploaded_planning_file(file_id)
        except Exception as error:
            logger.warning('Planning parse of copied tender file %s failed: %s', file_id, type(error).__name__)


# --- proposal draft schedule -----------------------------------------------------------------

PROPOSAL_DRAFT = 'proposal_draft'


def _proposal_generations(project):
    return project.generations.filter(is_deleted=False, intelligence__schedule_engine__policy=PROPOSAL_DRAFT)


def _planner_schedule_exists(project):
    """True when anyone other than the proposal build has started the schedule: a generation that is
    not a proposal draft, or a schedule version not made from one."""
    from apps.planning_intelligence.models import ScheduleVersion

    drafts = _proposal_generations(project)
    if project.generations.filter(is_deleted=False).exclude(pk__in=drafts).exists():
        return True
    return (ScheduleVersion.objects.filter(schedule__project=project, schedule__is_deleted=False, is_deleted=False)
            .exclude(source_generation__in=drafts).exists())


def _push_latest_proposal_schedule(quote, actor):
    """The project is created after the build that recorded the scope: give it that build's schedule now."""
    from .models import QuoteTechnicalProposalVersion

    latest = QuoteTechnicalProposalVersion.objects.filter(quote=quote).order_by('-version').first()
    draft = ((latest.content or {}).get('build_meta') or {}).get('planning_draft') if latest else None
    if not draft:
        return {'status': 'skipped', 'reason': 'no_draft'}
    try:
        return push_proposal_schedule(quote, actor, draft, proposal_version=latest.version)
    except Exception:
        logger.exception('Proposal schedule push after Planning setup failed for quote %s', quote.pk)
        return {'status': 'skipped', 'reason': 'failed'}


def push_proposal_schedule(quote, actor, draft, *, proposal_version=None):
    """Put the proposal's work schedule into the connected Planning project as a draft version.

    Returns {'status': created | unchanged | saved_not_calculated | skipped, ...}. Never changes a
    schedule a planner started, never sets the master schedule or a baseline, never raises."""
    from apps.planning_intelligence.config import DEFAULT_CALENDAR
    from apps.planning_intelligence.models import PlanningGeneration, PlanningProject
    from apps.planning_intelligence.services.schedule_materializer import materialize_generation
    from django.db.models import Max

    from .bid_preparation import PreparationConflict, _connection
    from .tailored_authoring import planning_activities

    if not draft:
        return {'status': 'skipped', 'reason': 'no_draft'}
    try:
        row, project = _connection(quote.deal, actor, write=True)
    except (PermissionDenied, NotFound):
        return {'status': 'skipped', 'reason': 'not_permitted'}
    except PreparationConflict:
        return {'status': 'skipped', 'reason': 'connection_conflict'}
    if not row or project is None:
        return {'status': 'skipped', 'reason': 'not_connected'}
    per_week = int((project.calendar_overrides or {}).get('working_days_per_week')
                   or DEFAULT_CALENDAR['working_days_per_week'])
    activities, missing = planning_activities(draft, per_week)
    payload = {'wbs': draft['wbs'], 'activities': activities}
    fingerprint = hashlib.sha256(json.dumps({'policy': PROPOSAL_DRAFT, **payload}, sort_keys=True,
                                            default=str).encode()).hexdigest()
    try:
        with transaction.atomic():
            project = PlanningProject.objects.select_for_update().get(pk=project.pk)
            existing = project.generations.filter(input_fingerprint=fingerprint).first()
            if existing is not None and existing.is_deleted:   # the planner removed this same draft
                return {'status': 'skipped', 'reason': 'removed_in_planning', 'planning_project_id': str(project.pk)}
            if existing is not None:
                return {'status': 'unchanged', 'planning_project_id': str(project.pk),
                        'generation_version': existing.version}
            if _planner_schedule_exists(project):
                return {'status': 'skipped', 'reason': 'planner_schedule', 'planning_project_id': str(project.pk)}
            label = f"Draft from Technical Proposal{f' v{proposal_version}' if proposal_version else ''}"
            generation = PlanningGeneration.objects.create(
                project=project, generated_by=actor, input_fingerprint=fingerprint, change_summary=label[:255],
                version=(project.generations.aggregate(value=Max('version'))['value'] or 0) + 1,
                intelligence={'schedule_engine': {
                    'policy': PROPOSAL_DRAFT, 'engine_version': draft.get('version'),
                    'ready_for_calculation': not missing, 'missing_information': missing,
                    'contract_duration': draft.get('contract_duration') or '',
                    'date_authority': 'relational_cpm', 'quote_id': str(quote.pk),
                    'proposal_version': proposal_version}},
                wbs=payload['wbs'], activities=activities,
                milestones=[item for item in activities if item.get('is_milestone')],
                validation=[{'code': 'source_information_not_specified', 'severity': 'warning',
                             'message': f"No duration for: {', '.join(missing)}."}] if missing else [],
                narrative='Proposed work schedule from the Technical Proposal, for the planner to review. '
                          'Step durations are proposed estimates; nothing is approved or baselined.')
            version, _run, _issues = materialize_generation(generation, requested_by=actor)
    except Exception:
        logger.exception('Proposal schedule push to Planning failed for quote %s', quote.pk)
        return {'status': 'skipped', 'reason': 'failed'}
    if version is None:
        return {'status': 'saved_not_calculated', 'planning_project_id': str(project.pk),
                'generation_version': generation.version, 'missing_durations': missing}
    return {'status': 'created', 'planning_project_id': str(project.pk), 'generation_version': generation.version,
            'schedule_version': version.version}


# --- BL0-BID ----------------------------------------------------------------------------------

def _current_version(project):
    from apps.planning_intelligence.models import ScheduleVersion

    version = project.master_schedule_version
    if version is not None and not version.is_deleted:
        return version
    return (ScheduleVersion.objects.filter(schedule__project=project, schedule__is_deleted=False, is_deleted=False)
            .order_by('-created_at').first())


def _bid_plan_payload(project, version):
    from apps.planning_intelligence.schedule_serializers import (
        ActivityRelationshipSerializer, ScheduleActivitySerializer, ScheduleVersionSerializer,
        ScheduleWBSNodeSerializer,
    )

    return json.loads(json.dumps({
        'project': {'id': project.pk, 'name': project.name, 'duration_months': project.duration_months,
                    'effective_date': project.effective_date, 'planned_end_date': project.planned_end_date},
        'version': ScheduleVersionSerializer(version).data,
        'wbs': ScheduleWBSNodeSerializer(version.wbs_nodes.filter(is_deleted=False), many=True).data,
        'activities': ScheduleActivitySerializer(version.activities.filter(is_deleted=False), many=True).data,
        'relationships': ActivityRelationshipSerializer(version.relationships.filter(is_deleted=False), many=True).data,
    }, cls=DjangoJSONEncoder))


def bid_plan_blockers(quote, actor, content):
    from .bid_plan_quality import bid_plan_evidence
    from .proposal_quality import connected_planning

    project, issue = connected_planning(quote, actor)
    if issue:
        return ['bid_plan_' + issue]
    version = _current_version(project)
    payload = _bid_plan_payload(project, version) if version else None
    return bid_plan_evidence(content, project, version, payload)[0]


def record_bid_plan_snapshot(quote, actor, *, proposal=None):
    """Freeze the verified plan as submitted. A strict tender must have a matching BL0."""
    from .bid_preparation import _connection
    from .models import QuoteBidPlanSnapshot
    from .tender_scope import latest_scope

    content = proposal.content if proposal is not None else {}
    strict = bool((content.get('build_meta') or {}).get('tender_basis'))

    existing = QuoteBidPlanSnapshot.objects.filter(quote=quote, submitted_version_hash=quote.submitted_version_hash).first()
    if existing:
        return existing, 'exists'
    try:
        row, project = _connection(quote.deal, actor, lock=strict)
    except Exception:
        return None, 'planning_not_accessible'
    if not row or project is None:
        return None, 'not_connected'
    version = _current_version(project)
    if version is None:
        return None, 'no_schedule'
    if strict:
        from apps.planning_intelligence.models import ScheduleVersion

        version = ScheduleVersion.objects.select_for_update().get(pk=version.pk)
    snapshot = _bid_plan_payload(project, version)
    scope = latest_scope(quote)
    if strict:
        from .bid_plan_quality import bid_plan_evidence

        basis = content['build_meta']['tender_basis']
        if not scope or scope.content.get('bid_basis') != basis or scope.source_snapshot != content.get('source_snapshot'):
            raise ValidationError({'technical_proposal': ['tender_basis_changed']})
        blockers, verified = bid_plan_evidence(content, project, version, snapshot)
        if blockers:
            raise ValidationError({'technical_proposal': blockers})
        snapshot['bid_basis'] = json.loads(json.dumps(verified, cls=DjangoJSONEncoder))
    digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    record = QuoteBidPlanSnapshot.objects.create(
        quote=quote, submitted_version_hash=quote.submitted_version_hash, planning_project_id=project.pk,
        schedule_version_id=version.pk, schedule_version_number=version.version, tender_scope=scope,
        snapshot=snapshot, snapshot_sha256=digest, created_by=actor)
    return record, 'recorded'


# --- read model -----------------------------------------------------------------------------

def planning_projection(quote):
    """Setup status of the latest scope and the bid snapshots, for the tender-scope endpoint."""
    from .models import PlanningSetupJob

    job = PlanningSetupJob.objects.filter(quote=quote).select_related('tender_scope').order_by('-created_at').first()
    setup = None
    if job is not None:
        summary = job.summary or {}
        setup = {'status': job.status, 'error_code': job.error_code, 'tender_scope_version': job.tender_scope.version,
                 'attempts': job.attempts, 'updated_at': job.updated_at.isoformat(),
                 **{key: summary[key] for key in ('planning_project_id', 'planning_project_name', 'created',
                                                  'copied_count', 'skipped', 'message', 'next_step') if key in summary},
                 'copied': [{key: item.get(key) for key in ('name', 'category', 'planning_file_id')}
                            for item in summary.get('copied') or []][:MAX_FILES]}
    snapshots = [{'id': str(row.pk), 'name': row.name, 'planning_project_id': str(row.planning_project_id),
                  'schedule_version_number': row.schedule_version_number, 'snapshot_sha256': row.snapshot_sha256,
                  'created_at': row.created_at.isoformat()} for row in quote.bid_plan_snapshots.all()[:20]]
    return {'setup': setup, 'bid_snapshots': snapshots}
