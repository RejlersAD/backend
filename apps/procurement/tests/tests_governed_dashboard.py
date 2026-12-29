from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.core.project_models import Project as EnterpriseProject
from apps.payroll.models import PublicHoliday
from apps.procurement.models import ProcurementReportingSnapshot, PurchaseOrder, PurchaseRequisition, Receipt, Vendor
from apps.procurement.services.governed_dashboard import build_dashboard, create_snapshot
from apps.procurement.services.purchase_order_analysis import working_days


class GovernedProcurementDashboardTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username='procurement.dashboard@test.invalid', password='test-only-password'
        )
        self.vendor = Vendor.objects.create(vendor_code='V-GOV-1', name='Governed Vendor')

    def _order(self, number, currency, amount, **updates):
        order = PurchaseOrder.objects.create(
            po_number=number,
            vendor=self.vendor,
            title='Governance test order',
            category='other',
            total_amount=Decimal(amount),
            currency=currency,
            status='sent',
            expected_delivery=timezone.localdate() - timedelta(days=2),
            created_by=self.user,
        )
        if updates:
            PurchaseOrder.objects.filter(pk=order.pk).update(**updates)
            order.refresh_from_db()
        return order

    def test_commitments_are_grouped_without_implicit_currency_conversion(self):
        self._order('PO-GOV-AED', 'AED', '100.00')
        self._order('PO-GOV-USD', 'USD', '25.00')

        payload = build_dashboard(self.user, {'scope': 'portfolio'})

        self.assertEqual(payload['metrics']['po_commitment'], [
            {'currency': 'AED', 'amount': '100.00'},
            {'currency': 'USD', 'amount': '25.00'},
        ])
        self.assertEqual(payload['metrics']['po_commitment_aed']['currency'], 'AED')
        self.assertEqual(payload['metrics']['po_commitment_aed']['amount'], '191.81')
        self.assertTrue(payload['metrics']['po_commitment_aed']['conversion_complete'])
        self.assertEqual(payload['metrics']['counts']['overdue_deliveries'], 2)
        self.assertIsNone(payload['metrics']['realized_savings'])

    def test_reporting_snapshot_is_immutable_and_audited(self):
        self._order('PO-GOV-SNAPSHOT', 'AED', '500.00')
        snapshot = create_snapshot(self.user, {'scope': 'portfolio', 'currency': 'AED'})

        self.assertTrue(snapshot.checksum)
        self.assertTrue(snapshot.calculations.filter(metric_key='po_commitment').exists())
        snapshot.reporting_currency = 'USD'
        with self.assertRaisesMessage(ValueError, 'immutable'):
            snapshot.save()

        with self.assertRaisesMessage(ValueError, 'immutable'):
            ProcurementReportingSnapshot.objects.get(pk=snapshot.pk).delete()

    def test_monthly_trend_uses_controlled_fx_and_excludes_drafts_and_cancelled_orders(self):
        self._order('PO-TREND-AED', 'AED', '100.00', po_date=date(2026, 1, 8))
        self._order('PO-TREND-USD', 'USD', '25.00', po_date=date(2026, 3, 8))
        self._order('PO-TREND-DRAFT', 'AED', '800.00', po_date=date(2026, 2, 8), status='draft')
        self._order('PO-TREND-CANCELLED', 'AED', '900.00', po_date=date(2026, 2, 8), status='cancelled')
        self._order('PO-TREND-OUTSIDE', 'AED', '1000.00', po_date=date(2025, 12, 31))

        payload = build_dashboard(self.user, {'period_start': '2026-01-01', 'period_end': '2026-03-31'})

        self.assertEqual(payload['spend_trend']['months'], [
            {'month': '2026-01', 'amount': '100.00', 'cumulative_amount': '100.00', 'order_count': 1, 'missing_currencies': []},
            {'month': '2026-02', 'amount': '0.00', 'cumulative_amount': '100.00', 'order_count': 0, 'missing_currencies': []},
            {'month': '2026-03', 'amount': '91.81', 'cumulative_amount': '191.81', 'order_count': 1, 'missing_currencies': []},
        ])
        self.assertEqual(payload['metrics']['po_commitment_aed']['amount'], '191.81')
        self.assertEqual(payload['supplier_spend_aed']['suppliers'][0]['percent'], 100)
        self.assertEqual(payload['purchase_order_status']['total'], 4)
        self.assertEqual(sum(row['count'] for row in payload['purchase_order_status']['statuses']), 4)

    def test_missing_fx_withholds_supplier_shares_and_cumulative_spend(self):
        self._order('PO-UNKNOWN-FX', 'ZZZ', '100.00', po_date=date(2026, 1, 8))
        self._order('PO-KNOWN-FX', 'AED', '100.00', po_date=date(2026, 2, 8))

        payload = build_dashboard(self.user, {'period_start': '2026-01-01', 'period_end': '2026-02-28'})

        self.assertFalse(payload['spend_trend']['conversion_complete'])
        self.assertEqual(payload['spend_trend']['missing_currencies'], ['ZZZ'])
        self.assertIsNone(payload['spend_trend']['months'][0]['amount'])
        self.assertEqual(payload['spend_trend']['months'][1]['amount'], '100.00')
        self.assertIsNone(payload['spend_trend']['months'][1]['cumulative_amount'])
        self.assertFalse(payload['supplier_spend_aed']['conversion_complete'])
        self.assertEqual(payload['supplier_spend_aed']['suppliers'], [])

    def test_order_coverage_keeps_one_issued_cohort_and_deduplicates_receipts(self):
        self._order('PO-FLOW-SENT', 'AED', '100.00', po_date=date(2026, 1, 8))
        acknowledged = self._order('PO-FLOW-ACK', 'AED', '100.00', po_date=date(2026, 1, 9), status='acknowledged')
        self._order('PO-FLOW-DRAFT', 'AED', '100.00', po_date=date(2026, 1, 10), status='draft')
        prior = self._order('PO-FLOW-PRIOR', 'AED', '100.00', po_date=date(2025, 12, 8))
        for index, order in enumerate([acknowledged, acknowledged, prior]):
            receipt = Receipt.objects.create(receipt_number=f'GR-FLOW-{index}', purchase_order=order, status='accepted')
            Receipt.objects.filter(pk=receipt.pk).update(receipt_date=date(2026, 2, 1))

        flow = build_dashboard(self.user, {'period_start': '2026-01-01', 'period_end': '2026-01-31'})['purchasing_flow']

        self.assertEqual(flow['purchase_orders'], 3)
        self.assertEqual(flow['issued_purchase_orders'], 2)
        self.assertEqual(flow['supplier_acknowledged_orders'], 1)
        self.assertEqual(flow['acknowledgement_percent'], 50)
        self.assertEqual(flow['orders_with_accepted_receipts'], 1)
        self.assertEqual(flow['receipt_coverage_percent'], 50)
        self.assertEqual(flow['accepted_receipts'], 0)

    def test_readiness_distinguishes_master_data_from_compliance(self):
        complete = Vendor.objects.create(
            vendor_code='V-GOV-COMPLETE', name='Complete supplier', tax_id='TAX',
            trade_license_number='LIC', contact_person='Owner', email='supplier@example.test',
            phone='123', address='Address', country='AE', audit_status='failed',
        )
        self._order('PO-READINESS-A', 'AED', '100.00')
        self._order('PO-READINESS-B', 'AED', '100.00', vendor=complete)
        Vendor.objects.create(vendor_code='V-GOV-OUTSIDE', name='Unrelated supplier')

        readiness = build_dashboard(self.user, {})['supplier_readiness']

        self.assertEqual(readiness['total'], 2)
        self.assertEqual(readiness['complete'], 0)
        self.assertEqual(readiness['incomplete'], 2)
        self.assertEqual(readiness['master_data_complete'], 1)
        self.assertEqual(readiness['master_data_complete_percent'], 50)

    def test_recent_decisions_include_recorded_supplier_and_approval_status(self):
        now = timezone.now()
        self._order('PO-DECISION', 'AED', '100.00', approved_at=now, approved_by=self.user)
        PurchaseRequisition.objects.create(
            pr_number='PR-DECISION', vendor=self.vendor, status='approved',
            approved_at=now, approved_by=self.user,
        )

        decisions = build_dashboard(self.user, {})['recent_decisions']

        self.assertEqual(len(decisions), 2)
        self.assertTrue(all(row['supplier'] == self.vendor.name and row['status'] == 'approved' for row in decisions))


class PurchaseOrderAnalysisTests(TestCase):
    """The figures behind the Procurement department's management overview."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(username='analysis@test.invalid', password='test-only-password')
        self.vendor = Vendor.objects.create(vendor_code='V-AN-1', name='Supplier A', icv_percentage=Decimal('42.50'), icv_expiry_date=date(2020, 1, 1))
        self.projects = {code: EnterpriseProject.objects.create(code=code, name=f'Project {code}') for code in ('RAD', 'RIN')}

    def _pr(self, number, budget, approved, **values):
        return PurchaseRequisition.objects.create(
            pr_number=number, vendor=self.vendor, status='converted', currency='AED', estimated_budget=budget,
            approved_at=timezone.make_aware(datetime.combine(approved, time(12))) if approved else None, **values,
        )

    def _po(self, number, value, project=None, pr=None, approved=None, **updates):
        order = PurchaseOrder.objects.create(
            po_number=number, vendor=self.vendor, title=number, category='other', total_amount=Decimal(value),
            currency='AED', status='sent', enterprise_project=self.projects.get(project), pr_reference=pr, approved_date=approved,
        )
        PurchaseOrder.objects.filter(pk=order.pk).update(**{'po_date': date(2026, 3, 2), **updates})
        return order

    def _analysis(self, access=None):
        return build_dashboard(self.user, {}, access=access)['order_analysis']

    def test_reproduces_the_department_sample(self):
        start = date(2026, 3, 2)  # Monday
        for number, project, value, saving, calendar_days in (
            ('PO-001', 'RAD', 420000, 80000, 10), ('PO-002', 'RIN', 290000, 60000, 16), ('PO-003', 'RAD', 180000, 40000, 9),
            ('PO-004', 'RIN', 510000, 90000, 14), ('PO-005', 'RAD', 120000, 30000, 21),
        ):
            pr = self._pr(f'PR-{number}', value + saving, start)
            self._po(number, value, project, pr, start + timedelta(days=calendar_days))
        self._po('PO-DRAFT', 999999, 'RAD', status='draft')

        result = self._analysis()

        self.assertEqual((result['amount'], result['order_count']), ('1520000.00', 5))
        self.assertEqual((result['savings']['amount'], result['savings']['percent']), ('300000.00', 16.5))
        self.assertEqual({row['record']: row['cycle_days'] for row in result['orders']}, {'PO-001': 8, 'PO-002': 12, 'PO-003': 7, 'PO-004': 10, 'PO-005': 15})
        compliance = result['compliance']
        self.assertEqual((compliance['percent'], compliance['within_target'], compliance['exceeded_target'], compliance['meets_target']), (60.0, 3, 2, False))
        self.assertEqual([(row['project'], row['amount'], row['percent']) for row in result['projects']], [('RIN', '800000.00', 52.6), ('RAD', '720000.00', 47.4)])
        self.assertEqual([(row['month'], row['order_count'], row['compliance']['within_target']) for row in result['months']], [('2026-03', 5, 3)])
        self.assertEqual([(row['supplier'], row['icv_percent'], row['icv_status']) for row in result['suppliers']], [('Supplier A', '42.50', 'Expired')])

    def test_missing_records_are_never_shown_as_savings_or_met_targets(self):
        day = date(2026, 3, 2)
        self._po('PO-NO-PR', 100, approved=day)
        self._po('PO-NO-DATES', 100, pr=self._pr('PR-NO-DATES', None, None))
        self._po('PO-BEFORE-PR', 100, pr=self._pr('PR-LATE', 150, day), approved=day - timedelta(days=1))
        self._po('PO-USD-BUDGET', 100, pr=self._pr('PR-USD', 150, day, price_remarks_data={'budget_recorded_currency': 'USD'}))
        shared = self._pr('PR-SHARED', 500, day)
        self._po('PO-SHARED-1', 100, pr=shared)
        self._po('PO-SHARED-2', 100, pr=shared)

        result = self._analysis()

        self.assertEqual(result['savings'], {'budget': '150.00', 'amount': '50.00', 'percent': 33.3, 'comparable_orders': 1})
        self.assertEqual(result['compliance']['measured_orders'], 0)
        self.assertEqual(result['compliance']['unmeasured_orders'], 6)
        self.assertIsNone(result['compliance']['percent'])
        self.assertIsNone(result['compliance']['meets_target'])

    def test_first_vendor_delivery_is_the_issue_date_and_holidays_do_not_count(self):
        PublicHoliday.objects.create(date=date(2026, 3, 4), name='Holiday')
        PublicHoliday.objects.create(date=date(2026, 3, 5), name='Inactive', is_active=False)
        PublicHoliday.objects.create(date=date(2026, 3, 6), name='Elsewhere', region='SA')
        attempts = [{'status': 'failed', 'smtp_accepted_at': None}, {'smtp_accepted_at': '2026-03-09T22:30:00+00:00'}, {'smtp_accepted_at': '2026-03-20T08:00:00+00:00'}]
        self._po('PO-SENT', 200, pr=self._pr('PR-SENT', 100, date(2026, 3, 2)), approved=date(2026, 3, 3), contact_persons={'_vendor_transmission_history': attempts})

        result = self._analysis()
        row = result['orders'][0]

        self.assertEqual(row['issued_on'], timezone.localtime(datetime(2026, 3, 9, 22, 30, tzinfo=dt_timezone.utc)).date().isoformat())
        self.assertEqual(row['cycle_days'], working_days(date(2026, 3, 2), date.fromisoformat(row['issued_on']), {date(2026, 3, 4)}))
        self.assertEqual(row['saving'], '-100.00')
        self.assertEqual(result['savings']['percent'], -100.0)

    def test_working_days_match_a_day_by_day_count(self):
        first, holidays = date(2026, 3, 1), {date(2026, 3, 4), date(2026, 3, 7), date(2026, 3, 20)}
        for offset in range(7):
            for length in range(40):
                start = first + timedelta(days=offset)
                days = [start + timedelta(days=step) for step in range(1, length + 1)]
                expected = sum(day.weekday() < 5 and day not in holidays for day in days)
                self.assertEqual(working_days(start, start + timedelta(days=length), holidays), expected)

    def test_missing_rate_withholds_totals_and_names_need_access(self):
        self._po('PO-ZZZ', 100, currency='ZZZ')
        self._po('PO-AED', 100)

        result = self._analysis(access={'orders': False, 'suppliers': False})

        self.assertIsNone(result['amount'])
        self.assertEqual(result['order_count'], 2)
        self.assertEqual((result['orders'], result['suppliers']), ([], []))
