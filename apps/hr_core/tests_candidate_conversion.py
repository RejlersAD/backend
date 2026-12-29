"""Talent Acquisition "Convert to Employee": candidate -> Create Employee wizard -> Hired + linked."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from apps.hr_core.models import (EmployeeMaster, HRAuditEvent, RecruitmentCandidate, RecruitmentFormInvitation,
                                 RecruitmentFormSubmission)
from apps.onboarding.models import OnboardingRecord
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.module_actions import ensure_module_actions
from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [path('api/v1/hr/', include('apps.hr_core.urls')),
               path('api/v1/onboarding/', include('apps.onboarding.urls'))]
secure_module_endpoints(urlpatterns)

CANDIDATES = '/api/v1/hr/recruitment-candidates/'
CREATE = '/api/v1/onboarding/onboarding/create_employee/'


@override_settings(ROOT_URLCONF=__name__)
class CandidateConversionTests(TestCase):
    def setUp(self):
        organization = Organization.objects.create(name='Conversion tests', code='conversion-tests')
        self.hr = get_user_model().objects.create_user('conversion-hr', email='conversion-hr@example.test')
        profile = UserProfile.objects.create(user=self.hr, organization=organization)
        role, _ = Role.objects.get_or_create(code='hr_admin', defaults={'name': 'HR admin', 'level': 4})
        UserRole.objects.create(user_profile=profile, role=role)
        for code in ('hr_management', 'hr_onboarding'):
            module, _ = Module.objects.get_or_create(code=code, defaults={'name': code})
            ensure_module_actions(Module, Permission, module_ids=[module.pk])
            RoleModule.objects.get_or_create(role=role, module=module)
            for permission in module.permissions.filter(action__in=('read', 'create', 'update', 'delete')):
                RolePermission.objects.get_or_create(role=role, permission=permission)
        self.client = APIClient()
        self.client.force_authenticate(self.hr)
        self.candidate = RecruitmentCandidate.objects.create(
            name='Amira Example', email='amira.personal@example.test', mobile='+971 50 123 4567',
            nationality='Jordan', position='Process Engineer', department='Engineering', status='Interview')

    def verify_pre_onboarding(self, data=None):
        invitation = RecruitmentFormInvitation.objects.create(
            candidate=self.candidate, owner=self.hr, kind='pre_onboarding', recipient=self.candidate.email,
            token_hash=f'conversion-{self.candidate.pk}', expires_at=timezone.now() + timedelta(days=5),
            state='verified')
        RecruitmentFormSubmission.objects.create(invitation=invitation, version=1, data=data or {
            'identity': {'first_name': 'Amira', 'family_name': 'Haddad', 'nationality': 'Jordanian', 'birth_date': '1991-04-02'},
            'contact': {'phone': '+971 55 765 4321'}})

    def payload(self, **extra):
        return {'first_name': 'Amira', 'surname': 'Haddad', 'email': 'amira.haddad@rejlers.ae',
                'mobile_phone': '+971557654321', 'joining_date': '2027-01-10', 'branch': 'RAD',
                'division': 'Engineering', 'job_title_uae': 'Process Engineer',
                'candidate_id': self.candidate.pk, **extra}

    def conversion(self):
        return self.client.get(f'{CANDIDATES}{self.candidate.pk}/').data['conversion']

    def test_conversion_waits_for_verified_form_or_selected_status(self):
        self.assertFalse(self.conversion()['allowed'])
        self.assertIn('Verify the pre-onboarding form', self.conversion()['reason'])
        self.assertEqual(self.client.get(f'{CANDIDATES}{self.candidate.pk}/employee-prefill/').status_code, 400)
        before = (EmployeeMaster.objects.count(), OnboardingRecord.objects.count())
        response = self.client.post(CREATE, self.payload(), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('candidate_id', response.data['errors'])
        self.assertEqual(before, (EmployeeMaster.objects.count(), OnboardingRecord.objects.count()))
        # Either route opens it: HR selects the candidate, or verifies the pre-onboarding form.
        self.candidate.status = 'Selected'
        self.candidate.save()
        self.assertTrue(self.conversion()['allowed'])
        self.candidate.status = 'Interview'
        self.candidate.save()
        self.verify_pre_onboarding()
        self.assertTrue(self.conversion()['allowed'])

    def test_prefill_uses_the_verified_pre_onboarding_form(self):
        self.verify_pre_onboarding()
        response = self.client.get(f'{CANDIDATES}{self.candidate.pk}/employee-prefill/')
        self.assertEqual(response.status_code, 200, response.data)
        employee = response.data['employee']
        self.assertEqual((employee['first_name'], employee['surname']), ('Amira', 'Haddad'))
        self.assertEqual(employee['nationality'], 'Jordanian')
        self.assertEqual(employee['mobile_phone'], '+971557654321')
        self.assertEqual(employee['job_title_uae'], 'Process Engineer')
        self.assertEqual(response.data['candidate']['reference'], f'CAN-{self.candidate.pk:04d}')

    def test_prefill_without_form_falls_back_to_the_candidate_record(self):
        self.candidate.status = 'Selected'
        self.candidate.save()
        employee = self.client.get(f'{CANDIDATES}{self.candidate.pk}/employee-prefill/').data['employee']
        self.assertEqual((employee['first_name'], employee['surname']), ('Amira', 'Example'))
        self.assertEqual(employee['mobile_phone'], '+971501234567')
        self.assertEqual(employee['nationality'], 'Jordan')

    def test_creating_the_employee_marks_candidate_hired_once(self):
        self.verify_pre_onboarding()
        response = self.client.post(CREATE, self.payload(), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data['candidate_id'], self.candidate.pk)
        self.candidate.refresh_from_db()
        employee = EmployeeMaster.objects.get(pk=response.data['employee_master_id'])
        self.assertEqual((self.candidate.status, self.candidate.employee), ('Hired', employee))
        self.assertEqual(str(employee.date_of_birth), '1991-04-02')
        self.assertEqual(self.client.get('/api/v1/hr/recruitment-forms/pre-onboarding/').data['forms'], [])
        conversion = self.conversion()
        self.assertFalse(conversion['allowed'])
        self.assertEqual(conversion['employee']['employee_number'], employee.employee_number)
        self.assertTrue(HRAuditEvent.objects.filter(action='recruitment.converted',
                                                    object_id=str(self.candidate.pk)).exists())
        # A second conversion is refused and creates nothing.
        before = (EmployeeMaster.objects.count(), OnboardingRecord.objects.count())
        again = self.client.post(CREATE, self.payload(first_name='Amira', surname='Second',
                                                      email='amira.second@rejlers.ae'), format='json')
        self.assertEqual(again.status_code, 400, again.data)
        self.assertIn('already been converted', again.data['error'])
        self.assertEqual(before, (EmployeeMaster.objects.count(), OnboardingRecord.objects.count()))

    def test_hired_status_is_set_only_by_conversion_and_is_final(self):
        url = f'{CANDIDATES}{self.candidate.pk}/'
        response = self.client.patch(url, {'status': 'Hired'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.verify_pre_onboarding()
        self.assertEqual(self.client.post(CREATE, self.payload(), format='json').status_code, 201)
        response = self.client.patch(url, {'status': 'Selected'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertEqual(self.client.patch(url, {'interview_notes': 'Joined'}, format='json').status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 400)
        self.assertTrue(RecruitmentCandidate.objects.filter(pk=self.candidate.pk).exists())

    def test_failed_employee_creation_leaves_the_candidate_unchanged(self):
        self.verify_pre_onboarding()
        response = self.client.post(CREATE, self.payload(mobile_phone='12345'), format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.candidate.refresh_from_db()
        self.assertEqual((self.candidate.status, self.candidate.employee_id), ('Interview', None))

    def test_plain_employee_creation_is_unchanged(self):
        payload = self.payload()
        payload.pop('candidate_id')
        response = self.client.post(CREATE, payload, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNone(response.data['candidate_id'])
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Interview')

    # --- After hiring: the status follows the onboarding case ---
    def hire(self, joining):
        self.candidate.status = 'Offer Accepted'
        self.candidate.save()
        response = self.client.post(CREATE, self.payload(joining_date=str(joining)), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.candidate.refresh_from_db()
        self.assertEqual(self.candidate.status, 'Hired')
        return OnboardingRecord.objects.get(canonical_employee=self.candidate.employee)

    def progress(self, record, status):
        record.status = status
        record.save()
        self.candidate.refresh_from_db()
        return self.candidate.status

    def move(self, status):
        return self.client.post(f'{CANDIDATES}{self.candidate.pk}/status/', {'status': status}, format='json')

    def test_status_follows_the_onboarding_case(self):
        record = self.hire(timezone.localdate() - timedelta(days=1))
        self.assertEqual(self.progress(record, 'initiated'), 'Hired')
        self.assertEqual(self.progress(record, 'documentation'), 'Onboarding')
        self.assertEqual(self.progress(record, 'completed'), 'Joined')
        self.assertEqual(self.progress(record, 'training'), 'Joined')

    def test_joined_waits_for_the_joining_date(self):
        record = self.hire(timezone.localdate() + timedelta(days=20))
        self.assertEqual(self.progress(record, 'completed'), 'Onboarding')
        self.assertIn('joining date', str(self.move('Joined').data))
        self.assertEqual(self.move('Selected').status_code, 400)
        EmployeeMaster.objects.filter(pk=self.candidate.employee_id).update(join_date=timezone.localdate())
        self.assertEqual(self.move('Joined').status_code, 200)
        self.assertEqual(self.client.delete(f'{CANDIDATES}{self.candidate.pk}/').status_code in (400, 403), True)
