"""Create Project from a Sales opportunity before award (decision 2026-12-24). Invented records only."""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import include, path
from rest_framework.routers import DefaultRouter

from apps.core.project_models import Project
from apps.planning_intelligence.models import PlanningProject
from apps.rbac.models import RolePermission
from apps.rbac.route_guard import secure_module_endpoints
from apps.sales.models import Deal, OpportunityAuditEvent
from apps.sales.views import DealViewSet
from .access_fixtures import grant_sales_actions
from .test_bid_preparation import PreparationFixtures

router = DefaultRouter()
router.register('deals', DealViewSet, basename='project-link-deals')
urlpatterns = [path('api/v1/sales/', include(router.urls)),
               path('api/v1/projects/', include('apps.core.project_urls'))]
secure_module_endpoints(urlpatterns)


@override_settings(ROOT_URLCONF=__name__)
class ProjectFromOpportunityTests(PreparationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        grant_sales_actions(self.actor, 'project_control')
        # The folder-setup waiver imports file_replica, which the sales test settings do not install; it never
        # applies to a create that names an opportunity, so these tests use the Project Control grants above.
        waiver = patch('apps.core.project_views.ProjectViewSet.module_grant_waived', return_value=False)
        waiver.start()
        self.addCleanup(waiver.stop)
        from decimal import Decimal
        Deal.objects.filter(pk=self.deal.pk).update(estimated_value=Decimal('950000.00'), location='Invented City')
        self.deal.refresh_from_db()

    def create(self, **extra):
        return self.api.post('/api/v1/projects/', {'code': 'PRE-001', 'name': 'Synthetic bid project',
                                                   'source_opportunity_id': str(self.deal.pk), **extra}, format='json')

    def test_candidates_list_open_opportunities_with_the_form_prefill(self):
        Deal.objects.create(deal_code='Q-BID-2', deal_name='Still qualifying', client=self.customer,
                            owner=self.actor, stage='qualified')
        response = self.api.get('/api/v1/sales/deals/project-candidates/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([row['code'] for row in response.data['results']], ['Q-BID-1'])
        prefill = response.data['results'][0]['prefill']
        self.assertEqual((prefill['name'], prefill['client_name'], prefill['start_date'], prefill['end_date'],
                          prefill['contract_value'], prefill['currency'], prefill['location']),
                         ('Synthetic bid', 'Synthetic Bid Client', '2027-01-01', '2027-06-30', '950000.00', 'AED',
                          'Invented City'))
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.api.get('/api/v1/sales/deals/project-candidates/').data['results'], [])

    def test_project_is_linked_to_the_opportunity_and_its_planning_project(self):
        self.attach()   # the opportunity's Planning project (proposal schedule draft lives here)
        response = self.create()
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNotNone(response.data['client_identity'])   # the response shows the client just linked
        project = Project.objects.get(code='PRE-001')
        self.deal.refresh_from_db()
        self.assertEqual(self.deal.pre_award_project_id, project.pk)
        self.assertIsNone(self.deal.converted_project_id)   # the award conversion stays governed
        self.assertEqual(project.client_id, self.customer.pk)
        self.assertEqual((project.custom_fields['award_state'], project.custom_fields['source_opportunity_code']),
                         ('pre_award', 'Q-BID-1'))
        self.assertEqual(PlanningProject.objects.get(pk=self.project.pk).enterprise_project_id, project.pk)
        self.assertTrue(OpportunityAuditEvent.objects.filter(opportunity=self.deal,
                                                             event_type='project_created_pre_award').exists())
        # The proposal's Planning connection still works (draft schedule push, planning excerpt).
        from apps.sales.bid_preparation import _connection
        row, planning = _connection(self.deal, self.actor, write=True)
        self.assertEqual(planning.pk, self.project.pk)

    def test_refused_without_sales_update_or_for_a_closed_or_linked_opportunity(self):
        RolePermission.objects.filter(permission__module__code='sales_opportunities',
                                      permission__action='update').delete()
        cache.clear()
        self.assertEqual(self.create().status_code, 403)
        self.assertFalse(Project.objects.filter(code='PRE-001').exists())   # nothing half-created
        grant_sales_actions(self.actor, 'sales_opportunities')
        cache.clear()
        Deal.objects.filter(pk=self.deal.pk).update(stage='lost')
        self.assertEqual(self.create().status_code, 400)
        Deal.objects.filter(pk=self.deal.pk).update(stage='proposal')
        self.assertEqual(self.create().status_code, 201)
        self.assertEqual(self.create(code='PRE-002').status_code, 400)   # one project per opportunity
        self.assertFalse(Project.objects.filter(code='PRE-002').exists())

    def test_lost_bid_cancels_the_pre_award_project(self):
        from apps.sales.workflow import close_opportunity

        self.create()
        self.deal.refresh_from_db()
        close_opportunity(self.deal, self.actor, outcome='lost', reason='Client chose another bidder')
        project = Project.objects.get(code='PRE-001')
        self.assertEqual(project.status, 'cancelled')
        self.assertEqual(project.custom_fields['award_state'], 'bid_closed')
        self.assertEqual(project.custom_fields['sales_link_history'][-1]['event'], 'cancelled_with_opportunity')
        self.assertTrue(OpportunityAuditEvent.objects.filter(opportunity=self.deal,
                                                             event_type='pre_award_project_cancelled').exists())

    def test_a_converted_project_is_never_cancelled(self):
        from apps.sales.project_link import cancel_pre_award_project

        self.create()
        self.deal.refresh_from_db()
        self.deal.converted_project_id = self.deal.pre_award_project_id
        self.assertIsNone(cancel_pre_award_project(self.deal, self.actor, 'closed'))
        self.assertEqual(Project.objects.get(code='PRE-001').status, 'planning')

    def test_portfolio_shows_the_sales_link(self):
        from apps.portfolio.connections import _sales

        self.create()
        project = Project.objects.get(code='PRE-001')
        result, _ = _sales(self.actor, [str(project.pk)], lambda code: True, None)
        self.assertEqual(result[str(project.pk)]['status'], 'linked')

    def test_shared_records_relink_respects_the_pre_award_client(self):
        from apps.core.shared_record_project import ProjectClientAdapter
        from apps.sales.models import Client
        from rest_framework.exceptions import ValidationError

        self.create()
        project = Project.objects.get(code='PRE-001')
        Project.objects.filter(pk=project.pk).update(client=None)
        other = Client.objects.create(client_code='OTHER', company_name='Other invented client',
                                      industry_type='other', account_manager=self.actor, status='active')
        with self.assertRaises(ValidationError):
            ProjectClientAdapter().apply(Project.objects.get(pk=project.pk), self.actor, {'client_id': str(other.pk)})

    def test_the_link_cannot_be_set_by_editing_the_opportunity(self):
        from apps.sales.serializers import DealCreateSerializer

        other = Project.objects.create(code='OTHER-1', name='Unrelated project', owner=self.actor)
        serializer = DealCreateSerializer(self.deal, data={'pre_award_project': str(other.pk)}, partial=True)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertNotIn('pre_award_project', serializer.validated_data)

    def test_prefill_leaves_values_the_project_form_cannot_take_blank(self):
        Deal.objects.filter(pk=self.deal.pk).update(scope_type='Free text scope', currency='XYZ')
        prefill = self.api.get('/api/v1/sales/deals/project-candidates/').data['results'][0]['prefill']
        self.assertEqual((prefill['scope_type'], prefill['currency']), ('', ''))
        Deal.objects.filter(pk=self.deal.pk).update(scope_type='other', currency='USD')
        prefill = self.api.get('/api/v1/sales/deals/project-candidates/').data['results'][0]['prefill']
        self.assertEqual((prefill['scope_type'], prefill['currency']), ('other', 'USD'))
