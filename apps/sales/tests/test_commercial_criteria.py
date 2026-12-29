"""Phase C: tender commercial terms against approved criteria, and tender disciplines against HR.

Synthetic tenders of different types; no client or tender text is real.
"""
from datetime import date

from django.test import SimpleTestCase, TestCase, override_settings

from apps.hr_core.models import EmployeeMaster
from apps.rbac.models import AuditLog
from apps.sales.company_evidence_models import CommercialCriterion
from apps.sales.evidence.commercial_evidence import commercial_evidence, compare
from apps.sales.evidence.commercial_terms import commercial_terms
from apps.sales.evidence.resource_evidence import match_disciplines, resource_evidence

from .access_fixtures import grant_sales_actions
from .test_opportunity_workspace import CONFIG
from .test_private_attachments import PrivateFixtures

URL = '/api/v1/sales/commercial-criteria/'


def source(name, *pages):
    return {'source_id': name, 'source_name': name,
            'chunks': [[f'Page {index}', text] for index, text in enumerate(pages, start=1)]}


ENGINEERING_ITT = source('01. ITT.pdf',
                         'The Work will be executed on a lump sum basis.\nPayment shall be made within sixty (60)\n'
                         'days of receipt of a valid invoice.',
                         'Liquidated damages for delay shall be 0.5% per week, up to a maximum of 10% of the '
                         'Contract Price. A retention of 5% shall be withheld from each invoice.')
SERVICES_RFQ = source('RFQ services.pdf',
                      'Pricing model: Time and materials rate card. Invoices are payable net 45. '
                      'The Contractor shall submit invoices within 5 days of month end.')
SUPPLY_TENDER = source('Supply tender.pdf',
                       'Document retention period is 10 years. Reimbursable expenses shall be invoiced monthly. '
                       'LDs apply at 1% per week of delay.')


FRAMEWORK_AGREEMENT = source('Framework agreement.pdf',
                             'If a disagreement is not settled amicably within sixty (60) DAYS, it goes to arbitration. '
                             'The Company shall pay amounts due within thirty (30) DAYS of receipt of the corresponding INVOICE. '
                             'Where the Company disputes an invoice that is payable, it shall within fourteen (14) DAYS give notice. '
                             'The Consultant shall pay each Subcontractor within forty-five (45) days of a valid invoice.')


def terms(*sources, everything=None):
    return commercial_terms(list(sources), everything or list(sources))


class TenderTermsTests(SimpleTestCase):
    def test_engineering_tender_terms_are_read_with_citations(self):
        found = terms(ENGINEERING_ITT)
        self.assertEqual([row['value'] for row in found['contract_type']], ['lump sum'])
        self.assertEqual(found['payment_period'][0]['number'], 60)      # wrapped over two PDF lines
        self.assertEqual(found['payment_period'][0]['source_page'], 'Page 1')
        self.assertEqual(found['delay_penalty_cap'][0]['number'], 10)   # the cap, not the weekly rate
        self.assertEqual(found['retention'][0]['value'], '5%')
        self.assertIn('retention of 5%', found['retention'][0]['source_text'])

    def test_services_rfq_net_days_and_invoice_submission_is_not_a_payment_period(self):
        found = terms(SERVICES_RFQ)
        self.assertEqual([row['number'] for row in found['payment_period']], [45])
        self.assertEqual(found['delay_penalty_cap'], [])

    def test_framework_agreement_payment_ignores_disputes_and_subcontractor_flow_down(self):
        found = terms(FRAMEWORK_AGREEMENT)
        self.assertEqual([row['number'] for row in found['payment_period']], [30])

    def test_unrelated_retention_expenses_and_uncapped_rates_are_not_terms(self):
        found = terms(SUPPLY_TENDER)
        self.assertEqual(found, {'contract_type': [], 'payment_period': [], 'delay_penalty_cap': [], 'retention': []})

    def test_labelled_contract_type_comes_first_and_other_files_fill_only_missing_terms(self):
        facts = {'contract_type': [{'value': 'Lump Sum Services', 'matched_rule': 'section_or_label',
                                    'source_file': 'SOW.pdf', 'source_page': 'Page 2', 'source_text': 'Contract type: Lump Sum Services'}]}
        conditions = source('General conditions.pdf', 'A retention of 10% applies. Payment within 90 days of invoice.')
        found = commercial_terms([SERVICES_RFQ], [SERVICES_RFQ, conditions], facts)
        self.assertEqual(found['contract_type'][0]['value'], 'Lump Sum Services')
        self.assertEqual([row['number'] for row in found['payment_period']], [45])   # the tender's own value
        self.assertEqual(found['retention'][0]['source_file'], 'General conditions.pdf')


class Criterion:
    def __init__(self, criterion, limit=None, accepted=()):
        self.criterion, self.accepted_values = criterion, list(accepted)
        self.limit_value = limit


class CompareTests(SimpleTestCase):
    def test_within_outside_and_unknown(self):
        found = terms(ENGINEERING_ITT)
        self.assertEqual(compare('payment_period', found['payment_period'], Criterion('payment_period', 60))[0], 'within')
        status, reason, outside = compare('payment_period', found['payment_period'], Criterion('payment_period', 45))
        self.assertEqual((status, [row['value'] for row in outside]), ('outside', ['60 days']))
        self.assertNotIn('45', reason)   # the confidential limit never appears in the result text
        self.assertEqual(compare('retention', found['retention'], None)[0], 'unknown')
        self.assertEqual(compare('retention', [], Criterion('retention', 5))[1],
                         'The tender does not state a retention percentage.')

    def test_contract_type_matches_every_word_of_an_accepted_type(self):
        rows = terms(ENGINEERING_ITT)['contract_type']
        self.assertEqual(compare('contract_type', rows, Criterion('contract_type', accepted=['Lump sum']))[0], 'within')
        self.assertEqual(compare('contract_type', rows, Criterion('contract_type', accepted=['Reimbursable', 'T&M']))[0],
                         'outside')
        tm = [{'value': 'T&M', 'number': None}]
        self.assertEqual(compare('contract_type', tm, Criterion('contract_type', accepted=['T&M']))[0], 'within')

    def test_different_tender_values_are_flagged(self):
        rows = [{'value': '30 days', 'number': 30}, {'value': '90 days', 'number': 90}]
        status, reason, _ = compare('payment_period', rows, Criterion('payment_period', 60))
        self.assertEqual(status, 'outside')
        self.assertIn('different values', reason)


@override_settings(**CONFIG)
class CommercialCriteriaApiTests(PrivateFixtures, TestCase):
    def grant(self):
        grant_sales_actions(self.actor, 'sales_commercial_criteria')

    def create(self, **fields):
        body = {'criterion': 'payment_period', 'limit_value': '60', 'basis': 'Finance policy on payment terms.'}
        body.update(fields)
        return self.api.post(URL, {key: value for key, value in body.items() if value is not None}, format='json')

    def test_separate_permission_is_enforced_for_reading_and_approving(self):
        grant_sales_actions(self.actor, 'sales_company_evidence')
        self.assertEqual(self.api.get(URL).status_code, 403)          # evidence access is not enough
        self.assertEqual(self.create().status_code, 403)
        self.grant()
        listing = self.api.get(URL)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual([row['code'] for row in listing.data['criterion_options']],
                         ['contract_type', 'payment_period', 'delay_penalty_cap', 'retention'])
        created = self.create()
        from apps.rbac.models import RolePermission
        RolePermission.objects.filter(permission__module__code='sales_commercial_criteria',
                                      permission__action='approve').delete()
        self.assertEqual(self.api.post(f"{URL}{created.data['id']}/approve/").status_code, 403)
        self.assertEqual(CommercialCriterion.objects.get().status, 'draft')

    def test_validation_has_no_built_in_limits(self):
        self.grant()
        self.assertEqual(self.create(criterion='margin').status_code, 400)
        self.assertEqual(self.create(limit_value='').status_code, 400)
        self.assertEqual(self.create(limit_value='45.5').status_code, 400)           # whole days
        self.assertEqual(self.create(limit_value='400').status_code, 400)
        self.assertEqual(self.create(criterion='retention', limit_value='120').status_code, 400)
        self.assertEqual(self.create(basis='').status_code, 400)
        self.assertEqual(self.create(criterion='contract_type', accepted_values=[]).status_code, 400)
        contract = self.create(criterion='contract_type', accepted_values=['Lump sum', ' lump SUM ', 'T&M'],
                               limit_value=None)
        self.assertEqual(contract.status_code, 201, contract.data)
        self.assertEqual(contract.data['accepted_values'], ['Lump sum', 'T&M'])
        self.assertEqual(self.create(criterion='contract_type', accepted_values=['Unit rates'], limit_value=None).status_code,
                         400)   # one draft per criterion
        retention = self.create(criterion='retention', limit_value='7.5')
        self.assertEqual(retention.data['limit_text'], '7.5%')

    def test_new_version_supersedes_and_life_cycle_is_audited(self):
        self.grant()
        first = self.create()
        self.assertEqual(self.api.post(f"{URL}{first.data['id']}/approve/").status_code, 200)
        self.assertEqual(self.api.patch(f"{URL}{first.data['id']}/", {'basis': 'x'}, format='json').status_code, 400)
        second = self.create(limit_value='45')
        self.assertEqual(second.data['version'], 2)
        approved = self.api.post(f"{URL}{second.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200)
        self.assertEqual(CommercialCriterion.objects.get(pk=first.data['id']).retire_reason, 'Superseded by version 2')
        self.assertEqual(self.api.post(f"{URL}{second.data['id']}/retire/", {'reason': 'Policy withdrawn'},
                                       format='json').status_code, 200)
        draft = self.create(limit_value='30')
        self.assertEqual(self.api.delete(f"{URL}{draft.data['id']}/").status_code, 204)
        # create, approve, create, supersede, approve, retire, create, delete
        self.assertEqual(AuditLog.objects.filter(resource_type='CommercialCriterion').count(), 8)


@override_settings(**CONFIG)
class ViewerRedactionTests(PrivateFixtures, TestCase):
    def evaluation(self):
        return {'commercial_terms': terms(ENGINEERING_ITT), 'opportunity_summary': {'project_facts': {'disciplines': [
            {'value': 'Process, piping and instrumentation engineering', 'source_file': 'SOW.pdf', 'source_page': 'Page 3'},
            {'value': 'Marine geotechnical specialists', 'source_file': 'SOW.pdf', 'source_page': 'Page 3'}]}}}

    def approve(self, criterion, **fields):
        return CommercialCriterion.objects.create(criterion=criterion, status='approved', basis='Policy',
                                                  created_by=self.actor, approved_by=self.actor, **fields)

    def test_limits_are_returned_only_to_commercial_criteria_users(self):
        self.approve('payment_period', limit_value=45)
        self.approve('contract_type', accepted_values=['Lump sum'])
        result = commercial_evidence(self.evaluation(), self.actor)
        rows = {row['term']: row for row in result['terms']}
        self.assertEqual(rows['payment_period']['status'], 'outside')
        self.assertEqual(rows['contract_type']['status'], 'within')
        self.assertEqual(rows['retention']['status'], 'unknown')           # no approved criterion yet
        self.assertEqual(rows['payment_period']['criterion']['version'], 1)
        self.assertNotIn('limit_text', rows['payment_period']['criterion'])
        self.assertFalse(result['can_view_limits'])
        self.assertNotIn('limit_text', str(result))
        self.assertFalse(any('45' in row['reason'] for row in result['terms']))
        grant_sales_actions(self.actor, 'sales_commercial_criteria')
        result = commercial_evidence(self.evaluation(), self.actor)
        self.assertEqual({row['term']: row['criterion'] and row['criterion'].get('limit_text') for row in result['terms']}
                         ['payment_period'], '45 days')

    def test_headcount_only_for_hr_users_and_availability_stays_unknown(self):
        for index, discipline in enumerate(['Process', 'Process', 'I&C', 'Piping', 'Process']):
            EmployeeMaster.objects.create(employee_number=f'SYN-{index}', employee_code=f'SYN-{index}',
                                          emp_code=f'SYN-{index}', first_name='Synthetic', last_name='Person',
                                          employment_status='exited' if index == 4 else 'active',
                                          join_date=date(2020, 1, 1), payroll_discipline=discipline)
        result = resource_evidence(self.evaluation(), self.actor)
        first, second = result['requirements']
        self.assertEqual(first['status'], 'represented')
        self.assertEqual([item['name'] for item in first['disciplines']], ['Piping', 'Process'])
        self.assertNotIn('employees', first['disciplines'][0])
        self.assertEqual(second['status'], 'unknown')
        self.assertEqual(result['availability']['status'], 'unknown')
        self.assertIn('not linked to employees', result['availability']['reason'])
        grant_sales_actions(self.actor, 'hr_management')
        result = resource_evidence(self.evaluation(), self.actor)
        counts = {item['name']: item['employees'] for item in result['requirements'][0]['disciplines']}
        self.assertEqual(counts, {'Piping': 1, 'Process': 2})              # exited staff are not counted


class DisciplineMatchTests(SimpleTestCase):
    def test_every_word_of_the_hr_discipline_must_appear(self):
        rows = match_disciplines([{'requirement': 'Project management and document control'}],
                                 [{'name': 'Project Management', 'employees': 3}, {'name': 'PM (RSI)', 'employees': 2}])
        self.assertEqual([item['name'] for item in rows[0]['disciplines']], ['Project Management'])

    def test_generic_hr_discipline_is_never_a_reliable_match(self):
        rows = match_disciplines([{'requirement': 'Human factors engineering'}],
                                 [{'name': 'Engineering', 'employees': 40}])
        self.assertEqual(rows[0]['status'], 'unknown')
