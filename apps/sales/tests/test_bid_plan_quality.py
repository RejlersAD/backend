from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.sales.bid_plan_quality import bid_plan_evidence
from apps.sales.tender_scope import TenderScopeIncomplete, tender_package_basis


class BidPlanQualityTests(SimpleTestCase):
    def setUp(self):
        self.package = {'number': 1, 'code': 'P11732', 'title': 'Chemical injection package replacement'}
        self.content = {'build_meta': {'acceptance': {'passed': True}, 'tender_basis': {
            'package_count': 1, 'packages': [self.package], 'overall_duration': {'value': '9 months'},
        }}, 'sections': [{'blocks': [
            {'type': 'part', 'text': 'APPENDIX II – LIST OF DELIVERABLES'},
            {'type': 'heading', 'level': 2, 'text': 'SCOPE 1: Chemical injection package replacement (P11732)'},
            {'type': 'table', 'columns': ['Sr. No.', 'Deliverable Title'], 'rows': [['1', 'Design basis']]},
        ]}]}
        self.project = SimpleNamespace(effective_date=date(2026, 1, 1), duration_months=Decimal('9'))
        self.version = SimpleNamespace(source_generation=SimpleNamespace(
            eddr=[{'wbs_code': '1.1', 'deliverable_name': 'Design basis'}]))
        self.snapshot = {'wbs': [{'id': 1, 'code': 'P11732', 'name': 'Scope 1', 'parent': None},
                                 {'id': 2, 'code': '1.1', 'name': 'Engineering', 'parent': 1}],
                         'activities': [{'wbs_node': 2, 'planned_start': '2026-01-01', 'planned_finish': '2026-10-01'}]}

    @staticmethod
    def xer(finish='2026-10-01', code='P11732'):
        return (f'%T\tPROJECT\n%F\tplan_start_date\tplan_end_date\n%R\t2026-01-01 00:00\t{finish} 00:00\n'
                f'%T\tPROJWBS\n%F\twbs_id\tparent_wbs_id\twbs_short_name\twbs_name\n'
                f'%R\t1\t\t{code}\tScope 1\n%R\t2\t1\t1.1\tEngineering\n'
                f'%T\tTASK\n%F\twbs_id\n%R\t2\n').encode()

    @patch('apps.planning_intelligence.services.schedule_exports.generate_schedule_export')
    def test_verified_plan_and_exact_freeze_basis(self, export):
        export.return_value = (self.xer(), '', '')
        blockers, evidence = bid_plan_evidence(self.content, self.project, self.version, self.snapshot)
        self.assertEqual(blockers, [])
        self.assertEqual(evidence['duration'], '9 months')
        self.assertEqual(evidence['package_ids'], ['P11732'])

    @patch('apps.planning_intelligence.services.schedule_exports.generate_schedule_export')
    def test_conflicting_p6_and_mdr_block_publication(self, export):
        export.return_value = (self.xer(finish='2026-05-01', code='P11733'), '', '')
        self.version.source_generation.eddr[0]['deliverable_name'] = 'Unrelated report'
        blockers, evidence = bid_plan_evidence(self.content, self.project, self.version, self.snapshot)
        self.assertEqual(set(blockers), {'p6_duration_mismatch', 'p6_package_mismatch', 'appendix_ii_mdr_mismatch'})
        self.assertIsNone(evidence)

    def test_missing_package_tor_blocks_loading(self):
        with self.assertRaisesRegex(TenderScopeIncomplete, 'Expected 11 unique resolved packages'):
            tender_package_basis({'rft_number': '6000116210'}, {}, [],
                                 {'required_package_counts': {'6000116210': 11}})

    def test_extra_project_code_cannot_disappear_from_the_wbs_count(self):
        from apps.sales.bid_plan_quality import package_ids

        extra = {'id': 3, 'code': 'P99999', 'name': 'Unexpected package', 'parent': None}
        self.assertEqual(package_ids([*self.snapshot['wbs'], extra], [self.package]), {'P11732', 'P99999'})
