"""Scenarios B and D: award -> project -> purchase order -> invoice -> project cost (synthetic data)."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.core.project_models import Project
from apps.core.shared_record_targets import search_targets
from apps.finance.models import (
    Invoice, InvoiceMatchStatus, InvoicePurchaseOrderAllocation, InvoiceStatus, ProcurementInvoiceStatus,
)
from apps.finance.services.payables import reconcile_invoice_status
from apps.procurement.models import PurchaseOrder, Vendor
from apps.project_control.models import CostLedgerEntry, Estimate
from apps.project_control.tests.test_enterprise_chain import APPROVAL_ROUTES
from apps.rbac.models import Module, Organization, Permission, UserProfile
from apps.rbac.module_actions import ensure_module_actions
from apps.sales.models import Quote
from apps.sales.tests import test_workflow as sales_flow
from apps.sales.workflow import (
    HANDOVER_REQUIRED_ITEMS, convert_to_project, decide_award, decide_handover, enter_negotiation,
    record_bid_decision, submit_award, submit_handover_for_acceptance, submit_qualification,
)

from .support import known_gap


@override_settings(RADAI_BUSINESS_APPROVAL_ROUTES=APPROVAL_ROUTES)
class AwardToProjectTests(TestCase):
    setUp = sales_flow.OpportunityWorkflowTests.setUp
    _attach_required_file = sales_flow.OpportunityWorkflowTests._attach_required_file

    def _accepted_handover(self):
        submit_qualification(self.opportunity, self.owner)
        self.opportunity = record_bid_decision(self.opportunity, self.approver, 'bid', 'Synthetic')
        Quote.objects.create(quote_number='CONN-Q', deal=self.opportunity, client=self.client, status='sent',
                             subtotal=Decimal('1000000'), tax_amount=Decimal('0'), total_amount=Decimal('1000000'),
                             currency='AED', valid_until=date.today(), prepared_by=self.owner)
        enter_negotiation(self.opportunity, self.owner)
        submit_award(self.opportunity, self.owner, reference='CONN-AWARD', award_date=date.today(),
                     award_value=Decimal('1000000'), handover_data={'payment_terms': '45 days'})
        self.opportunity = decide_award(self.opportunity, self.approver, approved=True)
        handover = self.opportunity.project_handover
        handover.checklist = {item: True for item in HANDOVER_REQUIRED_ITEMS}
        handover.save(update_fields=['checklist', 'updated_at'])
        submit_handover_for_acceptance(handover, self.owner)
        decide_handover(handover, self.project_manager, accepted=True, comment='Verified')

    def test_b1_conversion_carries_value_and_a_retry_creates_no_second_project(self):
        self._accepted_handover()
        _, project, created = convert_to_project(self.opportunity.pk, self.approver, project_code='CONN-001')
        _, again, created_again = convert_to_project(self.opportunity.pk, self.approver, project_code='CONN-002')
        self.assertTrue(created)
        self.assertFalse(created_again)
        self.assertEqual(project.pk, again.pk)
        self.assertEqual(project.contract_value, Decimal('1000000'))
        self.assertEqual(project.custom_fields['payment_terms'], '45 days')
        self.assertEqual(Project.objects.filter(code__startswith='CONN-').count(), 1)

    def test_b2_pre_award_project_with_an_awarded_estimate_can_still_be_converted(self):
        self._accepted_handover()
        project = Project.objects.create(code='CONN-PRE', name='Pre-award', owner=self.project_manager, currency='AED')
        self.opportunity.pre_award_project = project
        self.opportunity.save(update_fields=['pre_award_project', 'updated_at'])
        Estimate.objects.create(project=project, version=1, kind='awarded', title='Early estimate', currency='AED',
                                total_amount=Decimal('1'), created_by=self.owner)
        _, converted, _ = convert_to_project(self.opportunity.pk, self.approver, project_code=None)
        self.assertEqual(converted.pk, project.pk)
        self.assertEqual(
            list(Estimate.objects.filter(project=project, kind='awarded').order_by('version')
                 .values_list('version', 'total_amount')),
            [(1, Decimal('1')), (2, Decimal('1000000'))])


class PurchaseToCostTests(TestCase):
    def setUp(self):
        self.authority = get_user_model().objects.create_superuser(
            username='conn-authority', email='conn-authority@example.test', password='unused')
        self.project = Project.objects.create(code='COST-1', name='Cost project', owner=self.authority, currency='AED')
        self.vendor = Vendor.objects.create(vendor_code='CONN-V', name='Synthetic Vendor', status='active')

    def _order(self, **values):
        with self.captureOnCommitCallbacks(execute=True):
            return PurchaseOrder.objects.create(**{
                'po_number': 'CONN-PO', 'vendor': self.vendor, 'title': 'Materials', 'category': 'other',
                'total_amount': Decimal('600'), 'currency': 'AED', 'status': 'sent', 'enterprise_project': self.project,
                'approved_at': timezone.now(), 'approved_by': self.authority, **values})

    def _posted(self, kind):
        return sum(CostLedgerEntry.objects.filter(project=self.project, status='posted', entry_type=kind, is_deleted=False)
                   .values_list('amount', flat=True), Decimal('0'))

    def _invoice(self, **values):
        return Invoice.objects.create(**{
            'invoice_number': 'CONN-INV', 'vendor': self.vendor, 'vendor_name': self.vendor.name,
            'amount': Decimal('250'), 'total_amount': Decimal('250'), 'currency': 'AED',
            'original_filename': 'synthetic.pdf', 'file_path': 'tests/synthetic.pdf', **values})

    def test_d1_a_sent_order_becomes_a_project_commitment(self):
        self._order()
        self.assertEqual(self._posted('commitment'), Decimal('600'))

    def test_d2_an_order_sent_after_approval_becomes_a_commitment_at_once(self):
        order = self._order(status='draft')
        with self.captureOnCommitCallbacks(execute=True):
            order.status = 'sent'
            order.save(update_fields=['status', 'updated_at'])
        self.assertEqual(self._posted('commitment'), Decimal('600'))
        with self.captureOnCommitCallbacks(execute=True):
            order.save()
        self.assertEqual(self._posted('commitment'), Decimal('600'), 'A second save must not count the order twice.')

    def test_d6_an_approved_order_that_is_not_sent_is_not_a_commitment(self):
        self._order(status='draft')
        self.assertEqual(self._posted('commitment'), Decimal('0'))

    def test_d3_saving_a_verified_match_twice_posts_the_cost_once(self):
        order = self._order()
        with self.captureOnCommitCallbacks(execute=True):
            row = InvoicePurchaseOrderAllocation.objects.create(
                invoice=self._invoice(), purchase_order=order, allocated_amount=Decimal('250'), currency='AED',
                match_status=InvoiceMatchStatus.VERIFIED, verified_at=timezone.now(), verified_by=self.authority)
        with self.captureOnCommitCallbacks(execute=True):
            row.save()
        self.assertEqual(self._posted('actual'), Decimal('250'))

    @known_gap('G02', 'a failed three-way match does not stop "approved for payment"')
    def test_d4_an_invoice_with_a_match_exception_is_not_approved_for_payment(self):
        order = self._order()
        invoice = self._invoice(status=InvoiceStatus.APPROVED)
        InvoicePurchaseOrderAllocation.objects.create(
            invoice=invoice, purchase_order=order, allocated_amount=Decimal('250'), currency='AED',
            match_status=InvoiceMatchStatus.EXCEPTION)
        reconcile_invoice_status(invoice, user=self.authority)
        invoice.refresh_from_db()
        self.assertNotEqual(invoice.procurement_status, ProcurementInvoiceStatus.APPROVED_FOR_PAYMENT)

    def test_d5_shared_record_search_finds_the_enterprise_project(self):
        organization = Organization.objects.create(name='Search tests', code='SEARCH-CONN')
        UserProfile.objects.get_or_create(user=self.authority, defaults={'organization': organization, 'status': 'active'})
        module, _ = Module.objects.get_or_create(code='project_control', defaults={'name': 'Project Control'})
        ensure_module_actions(Module, Permission, module_ids=[module.pk])
        self.assertEqual(len(search_targets(self.authority, 'project', 'COST-1')['results']), 1)
        self.assertEqual(search_targets(self.authority, 'project', 'no such project')['results'], [])
