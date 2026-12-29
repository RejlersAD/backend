"""DEC-TP-002 Phase 2: tender scope to Planning setup and the BL0-BID bid plan snapshot."""
import io
from decimal import Decimal
from unittest.mock import patch
from uuid import uuid4

from django.core.cache import cache
from django.test import TestCase, override_settings

from apps.planning_intelligence.models import PlanningFile
from apps.planning_intelligence.schedule_models import ScheduleBaseline
from apps.sales.models import (
    BidPreparation, OpportunityWorkspace, OpportunityWorkspaceUpload, PlanningSetupJob, QuoteBidPlanSnapshot,
    QuoteTenderScope,
)
from apps.sales.planning_setup import (
    is_primary_tender_file, planning_category, planning_projection, queue_setup, record_bid_plan_snapshot,
    run_setup,
)
from apps.rbac.models import RolePermission
from .test_bid_preparation import PreparationFixtures


def _download(deal, actor, key, file_id):
    return io.BytesIO(b'synthetic tender bytes'), f'{file_id}.pdf'


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
@patch('apps.sales.planning_setup._parse')
@patch('apps.sales.planning_setup._dispatch')
@patch('apps.sales.private_attachments.download_private_file', side_effect=_download)
class PlanningSetupTests(PreparationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.workspace = OpportunityWorkspace.objects.create(opportunity=self.deal)

    def upload(self, name, folder='tender', provider='radai', size=100):
        return OpportunityWorkspaceUpload.objects.create(
            workspace=self.workspace, request_id=uuid4(), actor=self.actor, folder_key=folder, name=name,
            size=size, sha256=uuid4().hex * 2, provider=provider, status='ready')

    def scope(self, uploads, days=274, version=None, *, months=None):
        version = version or (QuoteTenderScope.objects.filter(quote=self.quote).count() + 1)
        content = {'schema': 'tender_scope_v1', 'scope_packages': [{'title': 'Process design'}],
                   'completion_period': {'text': f'{days} days', 'days': days} if days else None}
        if months is not None:
            content['completion_period'] = {'text': f'{months} months'}
        return QuoteTenderScope.objects.create(
            quote=self.quote, version=version, scope_hash=uuid4().hex * 2, source_keys=[f'upload:{u.pk}' for u in uploads],
            content=content, created_by=self.actor)

    def test_go_scope_creates_connected_project_and_copies_only_primary_files(self, *_):
        rft, mdr = self.upload('RFT Main Document.pdf'), self.upload('MDR register.xlsx')
        fees = self.upload('Schedule of Fees.xlsx')
        commercial = self.upload('Scope of Work pricing.xlsx', folder='commercial')
        remote = self.upload('Addendum 1.pdf', provider='sharepoint')
        # Pricing inside the RFT folder is excluded even though "RFT" marks a tender source.
        rft_pricing = self.upload('02_Tender/02_RFT/Doc313450091/RFT/PricingSchedule_Th-F.pdf')
        unpriced_sof = self.upload('RFT Unpriced SoF.docx')
        scope = self.scope([rft, mdr, fees, commercial, remote, rft_pricing, unpriced_sof], months=9)

        job = queue_setup(self.quote, self.actor, scope)
        result = run_setup(job.pk)

        job.refresh_from_db()
        self.assertEqual((result['status'], job.status), ('succeeded', 'succeeded'), job.summary)
        row = BidPreparation.objects.get(opportunity=self.deal)
        self.assertEqual(row.source_basis['origin'], 'tender_scope')
        self.assertEqual(row.source_basis['duration_basis'], 'tender_completion_period')
        self.assertEqual(row.planning_project.duration_months, Decimal('9'))
        self.assertEqual(row.planning_project.scope_summary, 'Opportunity scope')   # an existing summary is kept
        files = PlanningFile.objects.filter(project=row.planning_project)
        self.assertEqual(sorted(files.values_list('category', flat=True)), ['mdr', 'other'])
        self.assertEqual(job.summary['copied_count'], 2)
        self.assertEqual(job.summary['skipped'], [{'name': 'Addendum 1.pdf', 'reason': 'remote_file'}])
        self.assertTrue(job.summary['created'])
        # Replays never run twice or copy again.
        self.assertEqual(run_setup(job.pk), {'processed': False})
        self.assertEqual(PlanningFile.objects.filter(project=row.planning_project).count(), 2)

    def test_later_scope_adds_only_new_files_to_the_same_project(self, *_):
        rft = self.upload('RFT Main Document.pdf')
        run_setup(queue_setup(self.quote, self.actor, self.scope([rft])).pk)
        addendum = self.upload('Addendum 1.pdf')
        job = queue_setup(self.quote, self.actor, self.scope([rft, addendum], months=9))
        run_setup(job.pk)

        job.refresh_from_db()
        self.assertEqual(job.status, 'succeeded', job.summary)
        self.assertFalse(job.summary['created'])
        self.assertEqual([item['name'] for item in job.summary['copied']], [f'radai-{addendum.pk}.pdf'])
        self.assertEqual(BidPreparation.objects.count(), 1)
        project = BidPreparation.objects.get(opportunity=self.deal).planning_project
        self.assertEqual(project.duration_months, Decimal('9'))
        self.assertEqual(PlanningFile.objects.count(), 2)

    def test_superseded_scope_is_skipped(self, *_):
        first = queue_setup(self.quote, self.actor, self.scope([self.upload('RFT.pdf')]))
        self.scope([])
        run_setup(first.pk)
        first.refresh_from_db()
        self.assertEqual((first.status, first.error_code), ('skipped', 'superseded'))
        self.assertFalse(BidPreparation.objects.exists())

    def test_hand_connected_plan_is_never_changed(self, *_):
        job = queue_setup(self.quote, self.actor, self.scope([self.upload('RFT.pdf')]))
        self.attach()
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.error_code), ('skipped', 'manually_connected'))
        self.assertFalse(PlanningFile.objects.filter(project=self.project).exists())
        # Once connected by hand, a new scope does not queue at all.
        self.assertIsNone(queue_setup(self.quote, self.actor, self.scope([])))

    def test_no_go_decision_does_not_queue(self, *_):
        self.deal.bid_decision = 'no_bid'
        self.deal.save(update_fields=['bid_decision'])
        self.assertIsNone(queue_setup(self.quote, self.actor, self.scope([])))
        self.assertFalse(PlanningSetupJob.objects.exists())

    def test_requester_without_planning_access_is_skipped(self, *_):
        job = queue_setup(self.quote, self.actor, self.scope([self.upload('RFT.pdf')]))
        RolePermission.objects.filter(permission__module__code='planning_package', permission__action='create').delete()
        cache.clear()
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.error_code), ('skipped', 'not_permitted'), job.summary)
        self.assertFalse(BidPreparation.objects.exists())

    def test_duration_from_tender_completion_period_or_skipped(self, *_):
        self.deal.project_duration_months = None
        self.deal.save(update_fields=['project_duration_months'])
        job = queue_setup(self.quote, self.actor, self.scope([], days=None))
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual((job.status, job.error_code), ('skipped', 'duration_unknown'))

        job = queue_setup(self.quote, self.actor, self.scope([], days=365))
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'succeeded', job.summary)
        row = BidPreparation.objects.get(opportunity=self.deal)
        self.assertEqual(row.planning_project.duration_months.quantize(Decimal('0.01')), Decimal('11.99'))
        self.assertEqual(row.source_basis['duration_basis'], 'tender_completion_period')

    def test_contract_stated_in_years_creates_the_project(self, *_):
        scope = QuoteTenderScope.objects.create(
            quote=self.quote, version=1, scope_hash=uuid4().hex * 2, source_keys=[], created_by=self.actor,
            content={'schema': 'tender_scope_v1', 'completion_period': {'text': '3 years'}})
        job = queue_setup(self.quote, self.actor, scope)
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'succeeded', job.summary)
        self.assertEqual(BidPreparation.objects.get(opportunity=self.deal).planning_project.duration_months,
                         Decimal('36'))

    def test_projection_reports_setup_and_snapshots(self, *_):
        self.assertEqual(planning_projection(self.quote), {'setup': None, 'bid_snapshots': []})
        run_setup(queue_setup(self.quote, self.actor, self.scope([self.upload('RFT.pdf')])).pk)
        setup = planning_projection(self.quote)['setup']
        self.assertEqual((setup['status'], setup['copied_count'], setup['tender_scope_version']), ('succeeded', 1, 1))
        self.assertEqual(setup['next_step'], 'Run Analyze and Generate in the Planning project.')


DRAFT = {'version': 1, 'contract_duration': '',
         'wbs': [{'code': 'PROP', 'name': 'Invented contract', 'level': 0, 'parent_code': ''},
                 {'code': 'PROP.1', 'name': 'Execution', 'level': 1, 'parent_code': 'PROP'}],
         'activities': [
             {'id': 'PROP-START', 'name': 'Contract start', 'wbs_code': 'PROP', 'is_milestone': True,
              'original_duration_days': 0, 'predecessors': []},
             {'id': 'PROP-S01', 'name': 'Kick-off', 'wbs_code': 'PROP.1', 'original_duration_days': 5,
              'duration_source': 'proposal (proposed)', 'predecessors': [{'id': 'PROP-START', 'type': 'FS'}]},
             {'id': 'PROP-S02', 'name': 'Engineering', 'wbs_code': 'PROP.1', 'original_duration_days': 20,
              'duration_source': 'proposal (proposed)', 'predecessors': [{'id': 'PROP-S01', 'type': 'FS'}]}]}


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
@patch('apps.sales.planning_setup._parse')
@patch('apps.sales.planning_setup._dispatch')
class ProposalDraftScheduleTests(PreparationFixtures, TestCase):
    def connect(self):
        scope = QuoteTenderScope.objects.create(
            quote=self.quote, version=1, scope_hash=uuid4().hex * 2, source_keys=[], created_by=self.actor,
            content={'schema': 'tender_scope_v1', 'completion_period': {'text': '9 months'}})
        run_setup(queue_setup(self.quote, self.actor, scope).pk)
        return BidPreparation.objects.get(opportunity=self.deal).planning_project

    def versions(self, project):
        from apps.planning_intelligence.models import ScheduleVersion
        return ScheduleVersion.objects.filter(schedule__project=project, is_deleted=False)

    def test_draft_becomes_a_calculated_planning_version_once(self, *_):
        from apps.sales.planning_setup import push_proposal_schedule

        project = self.connect()
        result = push_proposal_schedule(self.quote, self.actor, DRAFT, proposal_version=3)
        self.assertEqual(result['status'], 'created', result)
        version = self.versions(project).get()
        self.assertEqual(sorted(version.activities.values_list('name', flat=True)),
                         ['Contract start', 'Engineering', 'Kick-off'])
        self.assertEqual(version.relationships.count(), 2)
        self.assertEqual(version.activities.get(external_id='PROP-S01').metadata['duration_source'],
                         'proposal (proposed)')   # the planner sees the duration is proposed
        self.assertEqual(version.source_generation.change_summary, 'Draft from Technical Proposal v3')
        project.refresh_from_db()
        self.assertIsNone(project.master_schedule_version_id)   # never made the master schedule
        self.assertFalse(ScheduleBaseline.objects.exists())     # nor a baseline
        # The same proposal schedule again: nothing new.
        self.assertEqual(push_proposal_schedule(self.quote, self.actor, DRAFT)['status'], 'unchanged')
        self.assertEqual(self.versions(project).count(), 1)
        # A changed proposal schedule replaces an earlier proposal draft with a new version.
        changed = {**DRAFT, 'activities': DRAFT['activities'][:2]}
        self.assertEqual(push_proposal_schedule(self.quote, self.actor, changed)['status'], 'created')
        self.assertEqual(self.versions(project).count(), 2)

    def test_missing_duration_is_saved_but_not_calculated(self, *_):
        from apps.sales.planning_setup import push_proposal_schedule

        project = self.connect()
        draft = {**DRAFT, 'activities': DRAFT['activities'] + [
            {'id': 'PROP-S03', 'name': 'Service', 'wbs_code': 'PROP.1', 'original_duration_days': None,
             'duration_text': '', 'predecessors': [{'id': 'PROP-START', 'type': 'FS'}]}]}
        result = push_proposal_schedule(self.quote, self.actor, draft)
        self.assertEqual((result['status'], result['missing_durations']), ('saved_not_calculated', ['Service']))
        self.assertFalse(self.versions(project).exists())
        self.assertTrue(project.generations.filter(is_deleted=False).exists())

    def test_planner_schedule_is_never_changed(self, *_):
        from apps.sales.planning_setup import push_proposal_schedule

        self.attach()   # connected by hand to a project whose planner already made a schedule
        result = push_proposal_schedule(self.quote, self.actor, DRAFT)
        self.assertEqual((result['status'], result['reason']), ('skipped', 'planner_schedule'))
        self.assertEqual(self.versions(self.project).count(), 1)

    def test_not_connected_or_not_permitted_is_skipped(self, *_):
        from apps.sales.planning_setup import push_proposal_schedule

        self.assertEqual(push_proposal_schedule(self.quote, self.actor, DRAFT),
                         {'status': 'skipped', 'reason': 'not_connected'})
        project = self.connect()
        RolePermission.objects.filter(permission__module__code='planning_package', permission__action='update').delete()
        cache.clear()
        self.assertEqual(push_proposal_schedule(self.quote, self.actor, DRAFT),
                         {'status': 'skipped', 'reason': 'not_permitted'})
        self.assertFalse(self.versions(project).exists())

    def test_proposal_draft_does_not_block_a_later_duration_correction(self, *_):
        from apps.sales.planning_setup import push_proposal_schedule

        project = self.connect()
        push_proposal_schedule(self.quote, self.actor, DRAFT)
        scope = QuoteTenderScope.objects.create(
            quote=self.quote, version=2, scope_hash=uuid4().hex * 2, source_keys=[], created_by=self.actor,
            content={'schema': 'tender_scope_v1', 'completion_period': {'text': '12 months'}})
        job = queue_setup(self.quote, self.actor, scope)
        run_setup(job.pk)
        job.refresh_from_db()
        self.assertEqual(job.status, 'succeeded', job.summary)
        project.refresh_from_db()
        self.assertEqual(project.duration_months, Decimal('12'))

    def test_setup_gives_a_new_project_the_schedule_of_the_build_that_recorded_the_scope(self, *_):
        from apps.sales.models import QuoteTechnicalProposalVersion

        QuoteTechnicalProposalVersion.objects.create(
            quote=self.quote, version=1, content={'build_meta': {'planning_draft': DRAFT}}, content_sha256='a' * 64,
            created_by=self.actor, reason='generated from tender')
        project = self.connect()
        job = PlanningSetupJob.objects.get()
        self.assertEqual(job.summary['proposal_schedule']['status'], 'created', job.summary)
        self.assertEqual(self.versions(project).get().source_generation.change_summary,
                         'Draft from Technical Proposal v1')

    def test_build_records_the_result_and_never_fails(self, *_):
        from apps.sales.proposal_engine_service import _push_planning_draft

        content = {'build_meta': {'planning_draft': DRAFT}, 'build_findings': [], 'revision': 2}
        with patch('apps.sales.planning_setup.push_proposal_schedule', side_effect=RuntimeError('planning down')):
            _push_planning_draft(self.quote, self.actor, content)
        self.assertEqual(content['build_meta']['planning_draft_result'], {'status': 'skipped', 'reason': 'failed'})
        self.assertEqual([f['code'] for f in content['build_findings']], ['PLANNING_DRAFT_SKIPPED'])
        self.connect()
        content = {'build_meta': {'planning_draft': DRAFT}, 'build_findings': [], 'revision': 2}
        _push_planning_draft(self.quote, self.actor, content)
        self.assertEqual([f['code'] for f in content['build_findings']], ['PLANNING_DRAFT_CREATED'])


class GoverningDurationTests(TestCase):
    ANALYSIS = {'governing': {'duration': {'value': '3 years', 'source': 'Tender/Bulletin 1.pdf', 'page': 1,
                                           'excerpt': '3 Years Contract for invented services'}},
                'needs_confirmation': []}

    def test_the_confirmed_contract_period_fills_a_missing_completion_period(self):
        from apps.sales.proposal_engine_service import _governing_duration

        facts, provenance = {}, {}
        _governing_duration(self.ANALYSIS, facts, provenance)
        self.assertEqual(facts['completion_period'], '3 years')
        self.assertEqual((provenance['completion_period']['source'], provenance['completion_period']['location']),
                         ('Tender/Bulletin 1.pdf', 'page 1'))

    def test_a_stated_period_a_conflict_or_an_unconfirmed_duration_is_kept(self):
        from apps.sales.proposal_engine_service import _governing_duration

        for provenance, analysis in (
                ({'completion_period': {'value': '24 months'}}, self.ANALYSIS),
                ({'completion_period': {'value': None, 'conflict': True}}, self.ANALYSIS),
                ({}, {**self.ANALYSIS, 'needs_confirmation': ['duration']})):
            facts, before = {}, dict(provenance)
            _governing_duration(analysis, facts, provenance)
            self.assertEqual((facts, provenance), ({}, before))


class TenderFileRulesTests(TestCase):
    def test_bid_plan_finish_for_a_contract_in_years(self):
        from datetime import date

        from apps.sales.bid_plan_quality import _end

        self.assertEqual(_end(date(2027, 1, 15), '3 years'), date(2030, 1, 15))
        self.assertIsNone(_end(date(2027, 1, 15), '1.5 years'))   # not a whole year: no exact date

    def test_primary_files_and_categories(self):
        def row(name, folder='tender'):
            return OpportunityWorkspaceUpload(name=name, folder_key=folder, source_path='')
        self.assertTrue(is_primary_tender_file(row('Request for Tender.pdf')))
        self.assertTrue(is_primary_tender_file(row('Project Schedule Requirements.pdf')))
        self.assertTrue(is_primary_tender_file(row('TQ 3 response.pdf', 'correspondence')))
        self.assertFalse(is_primary_tender_file(row('Schedule of Rates.xlsx')))
        self.assertFalse(is_primary_tender_file(row('Request for Tender.pdf', 'commercial')))
        self.assertEqual(planning_category('Master Deliverable Register.xlsx'), 'mdr')
        self.assertEqual(planning_category('EDDR.xlsx'), 'eddr')
        self.assertEqual(planning_category('Level 2 schedule.pdf'), 'schedule_requirements')
        self.assertEqual(planning_category('Scope of Work.pdf'), 'sow')
        self.assertEqual(planning_category('RFT.pdf'), 'other')


@override_settings(ROOT_URLCONF='apps.sales.tests.test_bid_preparation')
class BidPlanSnapshotTests(PreparationFixtures, TestCase):
    def submit(self):
        self.quote.submitted_version_hash = 'f' * 64
        self.quote.save(update_fields=['submitted_version_hash'])

    def test_snapshot_records_connected_schedule_once(self):
        self.attach()
        self.submit()
        record, reason = record_bid_plan_snapshot(self.quote, self.actor)
        self.assertEqual(reason, 'recorded')
        self.assertEqual((record.name, record.schedule_version_id, record.schedule_version_number),
                         ('BL0-BID', self.version.pk, 1))
        self.assertEqual(record.snapshot['project']['name'], self.project.name)
        self.assertEqual(len(record.snapshot_sha256), 64)
        again, reason = record_bid_plan_snapshot(self.quote, self.actor)
        self.assertEqual((again.pk, reason), (record.pk, 'exists'))
        with self.assertRaises(ValueError):
            record.save()
        self.assertFalse(ScheduleBaseline.objects.exists())   # Planning is never given a baseline

    def send(self):
        from django.utils import timezone
        self.quote.status, self.quote.approved_at = 'ready_to_submit', timezone.now()
        self.quote.save(update_fields=['status', 'approved_at'])
        with patch('apps.sales.proposal_workspace_service.publication_status', return_value={'ready': True}):
            return self.api.post(self.quote_url + 'send_to_client/', {'recipient': 'tenders@example.test'},
                                 format='json')

    def test_submission_records_bl0_and_reports_it(self):
        self.attach()
        response = self.send()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['bid_plan_snapshot']['status'], 'recorded')
        record = QuoteBidPlanSnapshot.objects.get()
        self.assertEqual(str(record.pk), response.data['bid_plan_snapshot']['id'])
        self.quote.refresh_from_db()
        self.assertEqual((self.quote.status, record.submitted_version_hash), ('submitted', self.quote.submitted_version_hash))

    def test_planning_failure_never_blocks_submission(self):
        self.attach()
        with patch('apps.sales.planning_setup._current_version', side_effect=RuntimeError('planning down')):
            response = self.send()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['bid_plan_snapshot'], {'id': None, 'status': 'failed'})
        self.quote.refresh_from_db()
        self.assertEqual(self.quote.status, 'submitted')
        self.assertFalse(QuoteBidPlanSnapshot.objects.exists())

    def test_snapshot_skipped_without_connection_or_schedule(self):
        self.submit()
        self.assertEqual(record_bid_plan_snapshot(self.quote, self.actor), (None, 'not_connected'))
        self.version.is_deleted = True
        self.version.save(update_fields=['is_deleted'])
        self.attach()
        self.assertEqual(record_bid_plan_snapshot(self.quote, self.actor), (None, 'no_schedule'))
        self.assertFalse(QuoteBidPlanSnapshot.objects.exists())
