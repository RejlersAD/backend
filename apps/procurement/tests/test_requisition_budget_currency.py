"""The PR budget is AED whatever the PR currency; older budgets are not relabelled."""

from decimal import Decimal
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.exceptions import ValidationError

from apps.procurement.models import PurchaseRequisition
from apps.procurement.services.governed_dashboard import _requisition_value_rows
from apps.procurement.services.requisition_budget import price_or_budget, requisition_budget
from apps.procurement.services.requisition_conversion import RequisitionConversionService
from apps.procurement.tests import test_procurement_crud_lifecycle as lifecycle, test_signed_pr_pdf_creation as signed_pdf
from apps.project_control.services.cost_ledger import source_value


class BudgetCurrencyRuleTests(SimpleTestCase):
    def test_unpriced_budget_is_never_reported_as_a_foreign_price(self):
        aed = {'budget_in_aed': '100.00'}
        self.assertEqual(price_or_budget(None, 'USD', Decimal('100'), aed), (Decimal('100'), 'AED'))
        self.assertEqual(price_or_budget(Decimal('30'), 'USD', Decimal('100'), aed), (Decimal('30'), 'USD'))
        self.assertEqual(price_or_budget(None, 'USD', None, {}), (None, 'USD'))
        pr = SimpleNamespace(total_price=None, estimated_budget=Decimal('100'), currency='USD',
                             price_remarks_data=aed, pr_number='PR-1')
        self.assertEqual(source_value('purchase_requisition', pr), (Decimal('100'), 'AED', 'PR-1'))

    def test_aed_budget_cannot_become_a_foreign_purchase_order_total(self):
        pr = SimpleNamespace(total_price=None, estimated_budget=Decimal('100'), currency='USD',
                             price_remarks_data={'budget_in_aed': '100.00'})
        with self.assertRaises(ValidationError):
            RequisitionConversionService._total_amount(pr)
        pr.currency = 'AED'
        self.assertEqual(RequisitionConversionService._total_amount(pr), Decimal('100'))


@override_settings(ROOT_URLCONF=lifecycle.__name__, TEAMS_APPROVAL_WEBHOOK_URL='', WEB_PUSH_VAPID_PRIVATE_KEY='')
class BudgetCurrencyAPITests(TestCase):
    setUp = lifecycle.ProcurementCRUDLifecycleTests.setUp
    url = '/api/v1/procurement/requisitions/'

    def patch(self, pr, **values):
        response = self.client.patch(f'{self.url}{pr.pk}/', values, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        pr.refresh_from_db()
        return requisition_budget(pr)

    def saved(self, currency, budget='100.00', **values):
        """A record as it was stored before the AED rule."""
        return PurchaseRequisition.objects.create(
            pr_number=f'RAD-GEN-PR-{PurchaseRequisition.objects.count() + 1:04d}_2026', title='Budget currency',
            requisition_type='general', issued_by=self.user, status='draft', currency=currency,
            estimated_budget=Decimal(budget), **values,
        )

    def test_new_budget_is_aed_for_every_pr_currency(self):
        for index, currency in enumerate(('AED', 'USD', 'EUR'), 1):
            with self.subTest(currency=currency):
                response = self.client.post(self.url, {
                    'pr_number': f'RAD-GEN-PR-{index:04d}_2026', 'requisition_type': 'general',
                    'title': 'New budget', 'currency': currency, 'estimated_budget': '500.00',
                    'total_price': '100.00', 'net_total_excl_vat': '100.00',
                }, format='json')
                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(response.data['currency'], currency)
                pr = PurchaseRequisition.objects.get(pk=response.data['id'])
                self.assertEqual(requisition_budget(pr), ('500.00', 'AED'))

    def test_changing_the_pr_currency_keeps_an_aed_budget(self):
        pr = self.saved('AED')
        self.assertEqual(self.patch(pr, currency='USD'), ('100.00', 'AED'))
        self.assertEqual(self.patch(pr, price_remarks_data={'payment_terms': 'Net 30'}), ('100.00', 'AED'))
        self.assertEqual(pr.price_remarks_data['payment_terms'], 'Net 30')

    def test_older_budget_is_not_relabelled_until_aed_is_entered(self):
        pr = self.saved('USD', price_remarks_data={'payment_terms': 'Net 30'})
        self.assertEqual(self.patch(pr, title='Unrelated edit'), (Decimal('100.00'), 'USD'))
        self.assertEqual(pr.price_remarks_data, {'payment_terms': 'Net 30'})
        self.assertEqual(self.patch(pr, currency='AED'), (Decimal('100.00'), 'USD'))
        self.assertEqual(self.patch(pr, price_remarks_data={}), (Decimal('100.00'), 'USD'))
        # Removing one old line leaves an old-currency total.
        self.assertEqual(self.patch(pr, estimated_budget='60.00', price_remarks_data={
            'budget_recorded_currency': 'USD'}), (Decimal('60.00'), 'USD'))
        self.assertEqual(self.patch(pr, estimated_budget='367.25'), ('367.25', 'AED'))
        self.assertNotIn('budget_recorded_currency', pr.price_remarks_data)

    def test_same_amount_can_be_confirmed_as_aed(self):
        pr = self.saved('USD')
        self.assertEqual(self.patch(pr, estimated_budget='100.00', price_remarks_data={
            'budget_in_aed': '100.00'}), ('100.00', 'AED'))

    def test_clearing_the_budget_removes_the_aed_amount(self):
        pr = self.saved('USD', price_remarks_data={'budget_in_aed': '100.00'})
        self.assertIn(self.patch(pr, estimated_budget=None)[0], (None, ''))

    def test_dashboard_groups_an_unpriced_budget_under_aed(self):
        ids = [self.saved('USD', price_remarks_data={'budget_in_aed': '100.00'}).pk,
               self.saved('USD', total_price=Decimal('30')).pk]
        self.assertEqual(_requisition_value_rows(PurchaseRequisition.objects.filter(pk__in=ids)), [
            {'currency': 'AED', 'amount': '100.00'}, {'currency': 'USD', 'amount': '30.00'},
        ])


class SignedPDFBudgetCurrencyTests(TestCase):
    setUp = signed_pdf.SignedPRPdfCreationTests.setUp
    _patch = signed_pdf.SignedPRPdfCreationTests._patch
    _import = signed_pdf.SignedPRPdfCreationTests._import

    def test_pdf_without_a_budget_keeps_the_saved_budget_currency(self):
        for metadata, expected in (({'budget_in_aed': '100.00'}, '100.00'), ({}, Decimal('100.00'))):
            with self.subTest(metadata=metadata):
                PurchaseRequisition.objects.all().delete()
                pr = PurchaseRequisition.objects.create(
                    pr_number=self.fields['pr_number'], status='draft', currency='USD',
                    estimated_budget=Decimal('100.00'), price_remarks_data=metadata,
                )
                self._import(create_new=False, manual_overrides={
                    **self.reviewed, 'vat_basis': 'none', 'entered_amount': '1250.50'})
                pr.refresh_from_db()
                self.assertEqual(pr.currency, 'AED')
                self.assertEqual(requisition_budget(pr), (expected, 'AED' if metadata else 'USD'))
