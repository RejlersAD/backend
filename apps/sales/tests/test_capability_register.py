"""Capability Register: approved statements of delivery, used to classify tender requirements."""
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.rbac.models import AuditLog, RolePermission
from apps.sales.company_evidence_models import CompanyCapability, CompanyEvidenceDocument
from apps.sales.evidence.capability_evidence import capability_evidence, match_register, requirement_rows

from .access_fixtures import grant_sales_actions
from .test_capability_evidence import evaluation
from .test_opportunity_workspace import CONFIG
from .test_private_attachments import PrivateFixtures

URL = '/api/v1/sales/company-capabilities/'


def entry(name, delivery='in_house', terms=(), partner=''):
    return {'id': name, 'name': name, 'terms': list(terms), 'delivery': delivery, 'partner_name': partner,
            'basis': 'Approved', 'source_document': None}


class RegisterMatchingTests(SimpleTestCase):
    def rows(self, *scope):
        return requirement_rows(evaluation(scope=list(scope)))

    def test_delivery_sets_the_requirement_status(self):
        rows = self.rows('Acoustic leak detection survey of the gas plant.',
                         'Marine piling design for the jetty extension.',
                         'HAZOP workshop facilitation for the new unit.',
                         'Cathodic protection monitoring of buried pipelines.',
                         'Topographic survey of the plot boundary.')
        result = match_register(rows, [
            entry('Acoustic leak detection'), entry('Marine piling design', 'not_offered'),
            entry('HAZOP', 'partner', partner='Partner Co'),
            entry('Corrosion protection', 'subcontract_only', terms=['cathodic protection'], partner='Sub Co')])
        self.assertEqual([row.get('status') for row in result],
                         ['verified', 'capability_gap', 'verified_partner', 'subcontract_needed', None])
        self.assertEqual(result[2]['capability']['partner_name'], 'Partner Co')

    def test_single_generic_word_never_matches_but_an_acronym_does(self):
        rows = self.rows('Engineering support for the plant shutdown.', 'FEED verification for the plant.')
        result = match_register(rows, [entry('Engineering', 'not_offered'), entry('FEED')])
        self.assertNotIn('status', result[0])
        self.assertEqual(result[1]['status'], 'verified')

    def test_most_specific_entry_wins(self):
        rows = self.rows('Subsea leak detection survey of the export line.')
        result = match_register(rows, [entry('Leak detection'), entry('Subsea leak detection', 'not_offered')])
        self.assertEqual(result[0]['status'], 'capability_gap')


@override_settings(**CONFIG)
class CapabilityRegisterTests(PrivateFixtures, TestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.today = timezone.localdate()

    def grant(self):
        grant_sales_actions(self.actor, 'sales_company_evidence')

    def document(self, status='approved', **dates):
        return CompanyEvidenceDocument.objects.create(
            category='capability', title='Capability statement', file_name='Capability statement.pdf',
            sha256='a' * 64, size=100, pages=1, status=status, uploaded_by=self.actor, **dates)

    def create(self, **fields):
        body = {'name': 'Acoustic leak detection', 'delivery': 'in_house', 'basis': 'Delivered by our NDT team.'}
        body.update(fields)
        return self.api.post(URL, {key: value for key, value in body.items() if value is not None}, format='json')

    def approved(self, **fields):
        created = self.create(**fields)
        self.assertEqual(created.status_code, 201, created.data)
        approved = self.api.post(f"{URL}{created.data['id']}/approve/")
        self.assertEqual(approved.status_code, 200, approved.data)
        return approved.data

    def test_service_permission_is_enforced_on_the_server(self):
        self.assertEqual(self.api.get(URL).status_code, 403)
        self.assertEqual(self.create().status_code, 403)
        self.grant()
        listing = self.api.get(URL)
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertTrue(listing.data['permissions']['approve'])
        self.assertIn('not_offered', [row['code'] for row in listing.data['delivery_options']])
        created = self.create()
        RolePermission.objects.filter(permission__module__code='sales_company_evidence',
                                      permission__action='approve').delete()
        self.assertEqual(self.api.post(f"{URL}{created.data['id']}/approve/").status_code, 403)
        self.assertEqual(CompanyCapability.objects.get().status, 'draft')
        RolePermission.objects.filter(permission__module__code='sales_company_evidence',
                                      permission__action='create').delete()
        self.assertEqual(self.create(name='Other capability').status_code, 403)

    def test_validation_partner_basis_and_duplicate_name(self):
        self.grant()
        self.assertEqual(self.create(delivery='maybe').status_code, 400)
        self.assertIn('partner', str(self.create(delivery='partner').data))
        self.assertIn('basis', str(self.create(basis='').data))
        self.assertEqual(self.create(source_document='not-a-uuid', basis='').status_code, 400)
        draft_document = self.document(status='draft')
        self.assertIn('approved library document', str(self.create(source_document=str(draft_document.pk), basis='').data))
        created = self.create(terms=['ALD', ' ald ', 'leak survey'])
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data['terms'], ['ALD', 'leak survey'])
        self.assertEqual(self.create(name='acoustic LEAK detection').status_code, 400)
        changed = self.api.patch(f"{URL}{created.data['id']}/", {'delivery': 'not_offered', 'partner_name': 'X'},
                                 format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(changed.data['partner_name'], '')   # only partner and subcontract entries name one

    def test_life_cycle_is_audited_and_approved_entries_are_locked(self):
        self.grant()
        document = self.document()
        approved = self.approved(source_document=str(document.pk), basis='')
        self.assertEqual(approved['source_document']['title'], 'Capability statement')
        identifier = approved['id']
        self.assertEqual(self.api.patch(f'{URL}{identifier}/', {'name': 'New'}, format='json').status_code, 400)
        self.assertEqual(self.api.delete(f'{URL}{identifier}/').status_code, 400)
        self.assertEqual(self.api.post(f'{URL}{identifier}/retire/', {}, format='json').status_code, 400)
        retired = self.api.post(f'{URL}{identifier}/retire/', {'reason': 'Team left'}, format='json')
        self.assertEqual(retired.status_code, 200, retired.data)
        self.assertEqual(retired.data['status'], 'retired')
        self.assertEqual(self.api.get(URL).data['capabilities'], [])
        self.assertEqual(len(self.api.get(URL, {'include_retired': 1}).data['capabilities']), 1)
        draft = self.create(name='Draft entry')
        self.assertEqual(self.api.delete(f"{URL}{draft.data['id']}/").status_code, 204)
        actions = list(AuditLog.objects.filter(resource_type='CompanyCapability').values_list('action', flat=True))
        self.assertEqual(sorted(actions), ['create', 'create', 'delete', 'update', 'update'])

    def test_approval_refuses_expired_entry_or_lost_basis(self):
        self.grant()
        expired = self.create(valid_until=(self.today - timedelta(days=1)).isoformat())
        self.assertEqual(self.api.post(f"{URL}{expired.data['id']}/approve/").status_code, 400)
        document = self.document()
        lost = self.create(name='Leak survey', source_document=str(document.pk), basis='')
        document.status = 'retired'
        document.save()
        refused = self.api.post(f"{URL}{lost.data['id']}/approve/")
        self.assertEqual(refused.status_code, 400)
        self.assertIn('retired or expired', str(refused.data))

    def test_opportunity_analysis_uses_only_approved_in_date_entries(self):
        self.grant()
        self.approved(name='Acoustic leak detection')
        self.approved(name='Marine piling design', delivery='not_offered', basis='Not a Rejlers service line.')
        draft = self.create(name='Topographic survey')                                   # draft: ignored
        old = self.approved(name='Cathodic protection', valid_until=(self.today + timedelta(days=1)).isoformat())
        CompanyCapability.objects.filter(pk=old['id']).update(valid_until=self.today - timedelta(days=1))
        tender = evaluation(scope=['Acoustic leak detection survey of the gas plant.',
                                   'Marine piling design for the jetty extension.',
                                   'Topographic survey of the plot boundary.',
                                   'Cathodic protection monitoring of buried pipelines.'])
        with patch('apps.sales.evidence.capability_evidence._document_text', side_effect=AssertionError('no documents')):
            result = capability_evidence(tender, self.today)
        self.assertEqual([row['status'] for row in result['requirements']],
                         ['verified', 'capability_gap', 'unknown', 'unknown'])
        self.assertEqual(result['status'], 'ready')
        self.assertEqual(result['library']['register_entries'], 2)
        self.assertEqual(result['counts']['capability_gap'], 1)
        self.assertEqual(result['requirements'][0]['capability']['approved_by'], self.actor.get_full_name() or self.actor.username)
        # A newly approved entry is used at once: the cache key follows the register.
        changed = self.api.patch(f"{URL}{draft.data['id']}/", {'delivery': 'subcontract_only',
                                                               'partner_name': 'Survey Co'}, format='json')
        self.assertEqual(changed.status_code, 200, changed.data)
        self.assertEqual(self.api.post(f"{URL}{draft.data['id']}/approve/").status_code, 200)
        result = capability_evidence(tender, self.today)
        self.assertEqual(result['requirements'][2]['status'], 'subcontract_needed')
