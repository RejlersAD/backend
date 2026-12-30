"""Every dashboard click must open exactly the documents its number counted."""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.core.project_models import Project as EnterpriseProject
from apps.procurement.models import PurchaseOrder, PurchaseRequisition, Receipt, Vendor
from apps.procurement.services.governed_dashboard import RECORD_SETS, build_dashboard, build_records
from apps.procurement.views import ProcurementGovernanceViewSet

YEAR = {'period_start': '2026-01-01', 'period_end': '2026-12-31'}


class DashboardDrilldownTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.first = User.objects.create_user(username='first', email='first@test.invalid', password='x', first_name='First')
        self.second = User.objects.create_user(username='second', email='second@test.invalid', password='x')
        self.a = Vendor.objects.create(vendor_code='V-A', name='Alpha')
        self.b = Vendor.objects.create(vendor_code='V-B', name='Beta')

    def order(self, number, vendor, amount, day, status='sent', **extra):
        po = PurchaseOrder.objects.create(
            po_number=number, vendor=vendor, title=number, category='other', total_amount=Decimal(amount),
            currency='AED', status=status, created_by=self.second, **extra)
        PurchaseOrder.objects.filter(pk=po.pk).update(po_date=day)
        po.refresh_from_db()
        return po

    def requisition(self, number, status, day=date(2026, 1, 5), **extra):
        pr = PurchaseRequisition.objects.create(pr_number=number, status=status, title=number, **extra)
        PurchaseRequisition.objects.filter(pk=pr.pk).update(
            created_at=timezone.make_aware(timezone.datetime(day.year, day.month, day.day, 9)))
        return pr

    def populate(self):
        self.order('A-JAN', self.a, '100', date(2026, 1, 10))
        received = self.order('A-FEB', self.a, '300', date(2026, 2, 10), status='acknowledged')
        self.order('B-FEB', self.b, '600', date(2026, 2, 12), status='completed', expected_delivery=date(2026, 3, 1), actual_delivery=date(2026, 3, 1))
        self.order('B-DRAFT', self.b, '50', date(2026, 2, 13), status='draft')
        self.order('A-CANCELLED', self.a, '70', date(2026, 3, 1), status='cancelled')
        for index in range(2):
            Receipt.objects.create(receipt_number=f'GR-{index}', purchase_order=received, status='accepted')
        self.requisition('PR-DRAFT', 'draft', vendor=self.a)
        self.requisition('PR-APPROVED', 'approved', vendor=self.a)
        self.requisition('PR-CONVERTED', 'converted', date(2026, 2, 5), vendor=self.b)
        self.requisition('PR-SUBMITTED', 'submitted', date(2026, 2, 6))

    def names(self, key, **params):
        payload = build_records(self.first, {**YEAR, 'set': key, **params})
        self.assertEqual(payload['count'], len(payload['ids']))
        self.assertEqual([row['id'] for row in payload['results']], payload['ids'])
        return {row['record'] for row in payload['results']}

    def test_every_number_matches_its_own_list_under_every_focus(self):
        self.populate()
        for focus in ({}, {'month': '2026-02'}, {'supplier': str(self.a.pk)}, {'po_status': 'draft'},
                      {'month': '2026-02', 'supplier': str(self.b.pk)}, {'day': '2026-02-10'}, {'icv': '25-50'}, {'icv': 'none'}):
            report = build_dashboard(self.first, {**YEAR, **focus})
            flow, counts, cycle = report['purchasing_flow'], report['metrics']['counts'], report['metrics']['cycle_time']
            expected = {
                'requisitions': flow['requisitions'], 'approved_requisitions': flow['approved_requisitions'],
                'pending_approvals': counts['pending_approvals'], 'purchase_orders': flow['purchase_orders'],
                'draft_orders': counts['draft_purchase_orders'], 'issued_orders': flow['issued_purchase_orders'],
                'acknowledged_orders': flow['supplier_acknowledged_orders'], 'received_orders': flow['orders_with_accepted_receipts'],
                'completed_orders': cycle['completed_order_population'], 'measurable_orders': cycle['on_time_delivery_population'],
                'overdue_orders': counts['overdue_deliveries'], 'pending_inspections': counts['pending_inspections'],
                'supplier_watch': counts['supplier_watch'], 'suppliers': report['supplier_readiness']['total'],
            }
            self.assertEqual(set(expected), set(RECORD_SETS))
            for key, count in expected.items():
                with self.subTest(focus=focus, key=key):
                    self.assertEqual(build_records(self.first, {**YEAR, **focus, 'set': key})['count'], count)

    def test_lists_contain_the_right_documents(self):
        self.populate()
        self.assertEqual(self.names('approved_requisitions'), {'PR-APPROVED', 'PR-CONVERTED'})
        self.assertEqual(self.names('issued_orders'), {'A-JAN', 'A-FEB', 'B-FEB'})
        self.assertEqual(self.names('received_orders'), {'A-FEB'})
        self.assertEqual(self.names('issued_orders', month='2026-02', supplier=str(self.a.pk)), {'A-FEB'})
        self.assertEqual(self.names('requisitions', month='2026-02'), {'PR-CONVERTED', 'PR-SUBMITTED'})

    def test_requisition_rows_read_like_the_register(self):
        self.requisition('PR-ROW', 'converted', total_price=Decimal('105'), net_total_excl_vat=Decimal('100'), currency='AED')
        row = build_records(self.first, {**YEAR, 'set': 'approved_requisitions'})['results'][0]
        self.assertEqual((row['status'], Decimal(row['value'])), ('Approved', Decimal('105')))

    def test_selected_chart_keeps_its_bars_while_the_rest_narrows(self):
        self.populate()
        by_month = build_dashboard(self.first, {**YEAR, 'month': '2026-01'})
        self.assertEqual([row['amount'] for row in by_month['spend_trend']['months'][:2]], ['100.00', '900.00'])
        self.assertEqual(by_month['metrics']['po_commitment_aed']['amount'], '100.00')
        self.assertEqual([row['supplier'] for row in by_month['supplier_spend_aed']['suppliers']], ['Alpha'])
        by_supplier = build_dashboard(self.first, {**YEAR, 'supplier': str(self.a.pk)})
        self.assertEqual([(row['supplier'], row['percent']) for row in by_supplier['supplier_spend_aed']['suppliers']], [('Beta', 60.0), ('Alpha', 40.0)])
        self.assertEqual(by_supplier['metrics']['po_commitment_aed']['amount'], '400.00')
        self.assertEqual(by_supplier['spend_trend']['months'][1]['amount'], '300.00')
        self.assertEqual(by_supplier['focus']['supplier_name'], 'Alpha')
        by_status = build_dashboard(self.first, {**YEAR, 'po_status': 'draft'})
        self.assertEqual(by_status['purchase_order_status']['total'], 5)
        self.assertEqual(by_status['purchasing_flow']['purchase_orders'], 1)
        self.assertEqual(by_status['purchasing_flow']['requisitions'], 4)

    def test_empty_selection_never_falls_back_to_every_supplier(self):
        self.assertEqual(build_dashboard(self.first, {})['supplier_readiness']['total'], 2)
        self.assertEqual(build_dashboard(self.first, {'month': '2020-01'})['supplier_readiness']['total'], 0)

    def test_invalid_selections_are_refused(self):
        for bad in ({'month': '2026-13'}, {'month': '2026-1'}, {'supplier': 'nope'}, {'po_status': 'unknown'},
                    {'supplier': '00000000-0000-0000-0000-000000000000'}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                build_dashboard(self.first, bad)
        with self.assertRaises(ValueError):
            build_records(self.first, {'set': 'everything'})

    def test_only_the_person_whose_turn_it_is_sees_a_requisition_as_theirs(self):
        workflow = [
            {'level': 0, 'stage': 'Project Manager', 'status': 'pending', 'user_id': str(self.first.pk), 'user_email': self.first.email, 'user_name': 'First Approver'},
            {'level': 1, 'stage': 'VP', 'status': 'pending', 'user_id': str(self.second.pk), 'user_email': self.second.email, 'user_name': 'Second Approver'},
        ]
        self.requisition('PR-TURN', 'submitted', approval_workflow_config=workflow)
        target = 'apps.procurement.services.requisition_workflow.eligible_stage_assignee'
        with patch(target, return_value=True):
            mine = build_dashboard(self.first, {})
            waiting = build_dashboard(self.second, {})
        self.assertEqual([(row['type'], row['owner'], row['mine']) for row in mine['actions']], [('pr_approval', 'You', True)])
        self.assertEqual([(row['type'], row['owner'], row['mine']) for row in waiting['actions']], [('awaiting_approval', 'First Approver', False)])
        self.assertEqual((mine['action_counts']['mine'], waiting['action_counts']['mine'], waiting['action_counts']['approvals']), (1, 0, 1))

    def test_action_tabs_count_overdue_drafts_and_deliveries(self):
        today = timezone.localdate()
        self.order('LATE', self.a, '10', today - timedelta(days=9), expected_delivery=today - timedelta(days=3))
        self.order('DRAFT', self.a, '10', today, status='draft')
        report = build_dashboard(self.first, {})
        self.assertEqual({key: report['action_counts'][key] for key in ('all', 'overdue', 'drafts', 'deliveries')},
                         {'all': 2, 'overdue': 1, 'drafts': 1, 'deliveries': 1})

    def test_issued_orders_by_day_and_year_and_supplier_icv_score(self):
        self.populate()
        Vendor.objects.filter(pk=self.a.pk).update(icv_percentage=Decimal('25'))
        self.order('A-2025', self.a, '40', date(2025, 5, 1))

        report = build_dashboard(self.first, YEAR)
        days, years = report['issued_periods']['days'], report['issued_periods']['years']
        self.assertEqual([(row['day'], row['order_count'], row['amount'], row['cumulative_amount']) for row in days], [
            ('2026-01-10', 1, '100.00', '100.00'), ('2026-02-10', 1, '300.00', '400.00'), ('2026-02-12', 1, '600.00', '1000.00')])
        self.assertEqual([(row['year'], row['order_count'], row['amount']) for row in years], [('2025', 1, '40.00'), ('2026', 3, '1000.00')])
        self.assertEqual(report['order_analysis']['icv'], {'average': 25.0, 'scored_orders': 2})

        # Every bar opens exactly the orders it counted, and choosing one keeps the others.
        for row in days:
            self.assertEqual(len(self.names('issued_orders', day=row['day'])), row['order_count'])
        chosen = build_dashboard(self.first, {**YEAR, 'day': '2026-02-10'})
        self.assertEqual((chosen['order_analysis']['order_count'], len(chosen['issued_periods']['days'])), (1, 3))

        # A score on the edge belongs to one range only, and the ranges cover every order.
        self.assertEqual(self.names('issued_orders', icv='25-50'), {'A-JAN', 'A-FEB'})
        self.assertEqual(self.names('issued_orders', icv='0-25'), set())
        self.assertEqual(self.names('issued_orders', icv='none'), {'B-FEB'})
        self.assertEqual(self.names('requisitions', icv='none'), {'PR-CONVERTED'})
        scored = build_dashboard(self.first, {**YEAR, 'icv': '25-50'})
        self.assertEqual([row['order_count'] for row in scored['issued_periods']['years']], [1, 2])

        for wrong in ({'day': '2026-02-31'}, {'day': '20260210'}, {'day': '2026-02-10', 'month': '2026-01'}, {'icv': '10-20'}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                build_dashboard(self.first, {**YEAR, **wrong})

    def test_project_values_follow_the_current_day_month_and_year(self):
        self.populate()
        rin, rad = (EnterpriseProject.objects.create(code=code, name=code) for code in ('RIN', 'RAD'))
        PurchaseOrder.objects.filter(po_number='A-JAN').update(enterprise_project=rin)
        PurchaseOrder.objects.filter(po_number='A-FEB').update(enterprise_project=rad)

        def periods(**params):
            report = build_dashboard(self.first, {**YEAR, **params})['issued_periods']
            return report['current'], {key: [(row['project'], row['amount'], row['percent']) for row in rows] for key, rows in report['projects'].items()}

        current, projects = periods(day='2026-02-10')
        self.assertEqual(current, {'day': '2026-02-10', 'month': '2026-02', 'year': '2026'})
        self.assertEqual(projects['day'], [('RAD', '300.00', 100.0)])
        self.assertEqual(projects['month'], [('No project linked', '600.00', 66.7), ('RAD', '300.00', 33.3)])
        self.assertEqual(projects['year'], [('No project linked', '600.00', 60.0), ('RAD', '300.00', 30.0), ('RIN', '100.00', 10.0)])

        # Without a chosen day, today is kept inside the chosen month and the period.
        with patch('apps.procurement.services.governed_dashboard.timezone.localdate', return_value=date(2026, 3, 5)):
            self.assertEqual(periods()[0]['day'], '2026-03-05')
            self.assertEqual(periods(month='2026-02')[0]['day'], '2026-02-28')
            self.assertEqual(periods(month='2026-04')[0]['day'], '2026-04-01')
            self.assertEqual(periods(period_start='2025-01-01', period_end='2025-12-31')[0]['day'], '2025-12-31')

    def test_supplier_and_service_values_use_the_same_orders_as_projects(self):
        self.populate()
        for number, text in (('A-JAN', 'Laser  scan'), ('A-FEB', 'laser scan\n'), ('B-FEB', '  ')):
            PurchaseOrder.objects.filter(po_number=number).update(pr_reference=self.requisition(f'PR-{number}', 'converted', product_service=text))
        report = build_dashboard(self.first, YEAR)

        def rows(source, name):
            return [(row[name], row['order_count'], row['amount'], row['percent']) for row in source]
        self.assertEqual(rows(report['order_analysis']['suppliers'], 'supplier'), [('Beta', 1, '600.00', 60.0), ('Alpha', 2, '400.00', 40.0)])
        self.assertEqual(rows(report['order_analysis']['services'], 'service'), [('No product or service recorded', 1, '600.00', 60.0), ('laser scan', 2, '400.00', 40.0)])
        chosen = build_dashboard(self.first, {**YEAR, 'day': '2026-02-10'})['issued_periods']
        self.assertEqual([(row['supplier'], row['amount']) for row in chosen['suppliers']['day']], [('Alpha', '300.00')])
        self.assertEqual([row['amount'] for row in chosen['services']['month']], ['600.00', '300.00'])

        # The filter behind a supplier row gives that row's figures.
        alpha = build_dashboard(self.first, {**YEAR, 'supplier': report['order_analysis']['suppliers'][1]['supplier_id']})
        self.assertEqual(alpha['order_analysis']['amount'], '400.00')

        closed = build_dashboard(self.first, YEAR, {'requisitions': False, 'orders': False, 'suppliers': False})
        for source in (closed['order_analysis'], *({kind: closed['issued_periods'][kind][grain] for kind in ('suppliers', 'services')} for grain in ('day', 'month', 'year'))):
            self.assertEqual((source['suppliers'], source['services']), ([], []))

    def test_a_missing_rate_withholds_the_running_total_from_then_on(self):
        self.order('AED', self.a, '10', date(2026, 1, 1))
        po = self.order('ZZZ', self.a, '10', date(2026, 1, 2))
        PurchaseOrder.objects.filter(pk=po.pk).update(currency='ZZZ')
        self.order('LATER', self.a, '10', date(2026, 1, 3))
        days = build_dashboard(self.first, YEAR)['issued_periods']['days']
        self.assertEqual([(row['amount'], row['cumulative_amount']) for row in days], [('10.00', '10.00'), (None, None), ('10.00', None)])

    def call(self, name, allowed, **params):
        request = APIRequestFactory().get('/', params)
        force_authenticate(request, user=self.first)
        with patch('apps.rbac.action_policy.request_action_allowed', side_effect=lambda _r, module, _a: module in allowed):
            return ProcurementGovernanceViewSet.as_view({'get': name})(request)

    def test_records_and_actions_respect_each_register_permission(self):
        self.populate()
        self.assertEqual(self.call('records', {'procurement'}, set='issued_orders').status_code, 403)
        self.assertEqual(self.call('records', set(), set='issued_orders').status_code, 403)
        allowed = self.call('records', {'procurement', 'procurement_orders'}, set='issued_orders')
        self.assertEqual((allowed.status_code, allowed.data['count']), (200, 3))
        self.assertEqual(self.call('records', {'procurement'}, set='nonsense').status_code, 400)
        report = self.call('dashboard', {'procurement', 'procurement_requisitions'})
        self.assertEqual({row['kind'] for row in report.data['actions']}, {'requisitions'})
        self.assertEqual(report.data['access']['orders'], False)
