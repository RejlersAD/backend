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

    def test_projection_reports_setup_and_snapshots(self, *_):
        self.assertEqual(planning_projection(self.quote), {'setup': None, 'bid_snapshots': []})
        run_setup(queue_setup(self.quote, self.actor, self.scope([self.upload('RFT.pdf')])).pk)
        setup = planning_projection(self.quote)['setup']
        self.assertEqual((setup['status'], setup['copied_count'], setup['tender_scope_version']), ('succeeded', 1, 1))
        self.assertEqual(setup['next_step'], 'Run Analyze and Generate in the Planning project.')


class TenderFileRulesTests(TestCase):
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
