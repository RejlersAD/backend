"""Workstream B (V-23): one end-to-end run of the cross-domain chain on synthetic data.

Go decision -> Planning connected -> award conversion -> Planning linked to the
enterprise Project -> EPC control WBS -> schedule activity mapped to WBS ->
requisition associated to WBS -> approved PO -> verified invoice allocation ->
commercial events -> posted cost ledger.

Every handoff uses the existing service; nothing here is a new integration.
"""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core.project_models import ProjectMember
from apps.finance.models import Invoice, InvoiceMatchStatus, InvoicePurchaseOrderAllocation
from apps.planning_intelligence.models import PlanningProject, Schedule, ScheduleActivity, ScheduleVersion
from apps.procurement.models import PurchaseOrder, PurchaseRequisition, Vendor
from apps.procurement.tests.approval_fixtures import grant_approval, set_position
from apps.project_control.epc_models import RequisitionWBSLink, WBSActivityLink
from apps.project_control.models import BudgetAllocation, CommercialEvent, CostLedgerEntry, WBSNode
from apps.project_control.services.epc import associate_requisition, save_activity_link, setup_epc_project
from apps.sales.models import BidPreparation, OpportunityAuditEvent, Quote
from apps.sales.tests import test_workflow as sales_flow  # module import: its TestCase is not re-collected
from apps.sales.tests.access_fixtures import grant_sales_actions
from apps.sales.workflow import (
    HANDOVER_REQUIRED_ITEMS, convert_to_project, decide_award, decide_handover, enter_negotiation,
    record_bid_decision, submit_award, submit_handover_for_acceptance, submit_qualification,
)

APPROVAL_ROUTES = {
    'sales_opportunities.Deal.bid_decision': {
        'positions': ['Business Development Manager'], 'pending_states': ['qualified'], 'state_field': 'stage'},
    'sales_opportunities.Deal.approve_award': {
        'positions': ['Business Development Manager'], 'pending_states': ['award_pending'], 'state_field': 'stage',
        'submitter_field': 'award_submitted_by_id'},
    'sales_opportunities.Deal.reject_award': {
        'positions': ['Business Development Manager'], 'pending_states': ['award_pending'], 'state_field': 'stage',
        'submitter_field': 'award_submitted_by_id'},
}


@override_settings(RADAI_BUSINESS_APPROVAL_ROUTES=APPROVAL_ROUTES)
class EnterpriseChainTests(TestCase):
    setUp = sales_flow.OpportunityWorkflowTests.setUp
    _attach_required_file = sales_flow.OpportunityWorkflowTests._attach_required_file

    def test_award_to_cost_ledger_chain(self):
        # The Go-decision maker needs opportunity update and Planning create (existing connection rule).
        grant_sales_actions(self.approver, 'sales', 'sales_opportunities', 'planning_package')

        # 1. Sales: qualification and Go decision connect a Planning project.
        submit_qualification(self.opportunity, self.owner)
        self.opportunity = record_bid_decision(self.opportunity, self.approver, 'bid', 'Strategic client')
        skipped = OpportunityAuditEvent.objects.filter(opportunity=self.opportunity,
                                                       event_type='bid_preparation_auto_skipped').first()
        self.assertIsNone(skipped, f'Planning not connected at Go: {skipped and skipped.data}')
        planning = BidPreparation.objects.get(opportunity=self.opportunity).planning_project
        self.assertIsNone(planning.enterprise_project_id)

        # 2. Award, handover and conversion create the enterprise Project and link Planning.
        Quote.objects.create(quote_number='CHAIN-Q', deal=self.opportunity, client=self.client, status='sent',
                             subtotal=Decimal('1000000'), tax_amount=Decimal('0'), total_amount=Decimal('1000000'),
                             currency='AED', valid_until=date.today(), prepared_by=self.owner)
        enter_negotiation(self.opportunity, self.owner)
        submit_award(self.opportunity, self.owner, reference='PO-CHAIN', award_date=date.today(),
                     award_value=Decimal('1000000'), handover_data={'payment_terms': '45 days'})
        self.opportunity = decide_award(self.opportunity, self.approver, approved=True)
        handover = self.opportunity.project_handover
        handover.checklist = {item: True for item in HANDOVER_REQUIRED_ITEMS}
        handover.save(update_fields=['checklist', 'updated_at'])
        submit_handover_for_acceptance(handover, self.owner)
        decide_handover(handover, self.project_manager, accepted=True, comment='Verified')
        _, project, created = convert_to_project(self.opportunity.pk, self.approver, project_code='CHAIN-001')
        self.assertTrue(created)
        planning.refresh_from_db()
        self.assertEqual(planning.enterprise_project_id, project.pk)

        # 3. Project Control: EPC foundation creates the control WBS.
        authority = get_user_model().objects.create_superuser(
            username='chain-authority', email='chain-authority@example.test', password='unused')
        grant_approval(authority, 'project_control', 'planning_package')
        set_position(authority)
        ProjectMember.objects.get_or_create(project=project, user=authority, defaults={'role': 'project_manager'})
        project = setup_epc_project(project, {
            'code': project.code, 'name': project.name, 'client_name': 'National Energy Co',
            'owner': project.owner_id, 'start_date': '2026-01-01', 'end_date': '2026-12-31',
            'currency': 'AED', 'scope_type': 'epc'}, user=authority)
        nodes = list(WBSNode.objects.filter(project=project).order_by('sort_order'))
        self.assertGreaterEqual(len(nodes), 2)
        procurement_node = nodes[1]

        # 4. Planning schedule activity mapped to control WBS.
        schedule = Schedule.objects.create(project=planning, name='Master', code='MASTER', planned_start=date(2026, 1, 1))
        version = ScheduleVersion.objects.create(schedule=schedule, version=1, status='baselined', created_by=authority)
        activity = ScheduleActivity.objects.create(version=version, external_id='ACT-P', name='Procure',
                                                   planned_start=date(2026, 1, 1), planned_finish=date(2026, 6, 30))
        save_activity_link(project, {'wbs_node': procurement_node.pk, 'activity': activity.pk,
                                     'link_type': 'procurement'}, user=authority)
        self.assertTrue(WBSActivityLink.objects.filter(project=project, activity=activity).exists())

        # 5. Procurement: requisition associated to project and WBS.
        pr = PurchaseRequisition.objects.create(pr_number='CHAIN-PR', project=project.code, status='approved')
        associate_requisition(project, {'requisition': str(pr.pk), 'wbs_node': procurement_node.pk,
                                        'reason': 'Chain verification'}, user=authority)
        pr.refresh_from_db()
        self.assertEqual(pr.enterprise_project_id, project.pk)
        self.assertTrue(RequisitionWBSLink.objects.filter(requisition=pr, wbs_node=procurement_node).exists())

        # 6. Budget, approved PO and verified invoice allocation flow into commercial events and the ledger.
        BudgetAllocation.objects.create(project=project, wbs_node=procurement_node, code='CHAIN-B', name='Materials',
                                        amount=Decimal('1000'), currency='AED', status='approved',
                                        approved_by=authority, approved_at=timezone.now())
        vendor = Vendor.objects.create(vendor_code='CHAIN-V', name='Chain Vendor', status='active')
        with self.captureOnCommitCallbacks(execute=True):
            order = PurchaseOrder.objects.create(
                po_number='CHAIN-PO', vendor=vendor, title='Materials', category='other', pr_reference=pr,
                total_amount=Decimal('600'), currency='AED', status='sent', enterprise_project=project,
                approved_at=timezone.now(), approved_by=authority)
        invoice = Invoice.objects.create(invoice_number='CHAIN-INV', vendor=vendor, vendor_name=vendor.name,
                                         amount=Decimal('250'), total_amount=Decimal('250'), currency='AED',
                                         original_filename='chain.pdf', file_path='tests/chain.pdf')
        with self.captureOnCommitCallbacks(execute=True):
            InvoicePurchaseOrderAllocation.objects.create(
                invoice=invoice, purchase_order=order, allocated_amount=Decimal('250'), currency='AED',
                match_status=InvoiceMatchStatus.VERIFIED, verified_at=timezone.now(), verified_by=authority)

        events = CommercialEvent.objects.filter(project=project)
        self.assertEqual(set(events.values_list('event_type', flat=True)), {'po_approved', 'invoice_verified'})
        self.assertFalse(events.filter(ledger_rebuilt=False).exists())
        posted = CostLedgerEntry.objects.filter(project=project, status='posted', is_deleted=False)
        totals = {kind: sum(posted.filter(entry_type=kind).values_list('amount', flat=True), Decimal('0'))
                  for kind in ('budget', 'commitment', 'actual')}
        self.assertEqual(totals, {'budget': Decimal('1000'), 'commitment': Decimal('600'), 'actual': Decimal('250')})
        self.assertTrue(PlanningProject.objects.filter(pk=planning.pk, enterprise_project=project).exists())
