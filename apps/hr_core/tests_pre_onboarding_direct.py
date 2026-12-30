from datetime import timedelta
from unittest.mock import Mock, patch
import hashlib
from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from . import tests_candidate_forms as fixtures
from .models import RecruitmentCandidate, RecruitmentFormInvitation, RecruitmentFormSubmission


@override_settings(ROOT_URLCONF='apps.hr_core.tests_candidate_forms', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class DirectPreOnboardingTests(TestCase):
    setUp = fixtures.CandidateFormsTests.setUp

    def start(self):
        created = self.hr_client.post('/api/v1/hr/recruitment-application-links/', {'kind': 'pre_onboarding'}, format='json')
        self.assertEqual(created.status_code, 201)
        token = created.data['link'].split('#apply=')[1]
        first = self.public.post('/api/v1/candidate-forms/apply/', {'token': token}, format='json')
        second = self.public.post('/api/v1/candidate-forms/apply/', {'token': token}, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertNotEqual(first.data['session'], second.data['session'])
        self.public.credentials(HTTP_AUTHORIZATION=f"Bearer {first.data['session']}")
        return first.data, second.data

    def data(self):
        return {'identity': {'first_name': 'New', 'family_name': 'Applicant', 'birth_date': '1990-01-01', 'nationality': 'Indian'},
                'contact': {'email': 'new@example.test', 'phone': '+971 50 123 4567'},
                'emergency': {'name': 'Emergency', 'phone': '+971 50 123 4568', 'relationship': 'Sibling'},
                'documents': {f'{kind}_status': 'later' for kind in ('eid', 'passport', 'degree', 'rejlers_cv', 'coc', 'resign', 'marksheet')},
                'beneficiary': {'candidate_name': 'New Applicant', 'beneficiary_name': 'Family Member', 'beneficiary_relationship': 'Sibling', 'typed_name': 'New Applicant', 'date': '2026-10-22', 'accepted': True}}

    def test_blank_direct_form_has_no_position_or_registration_and_drafts_are_isolated(self):
        before = RecruitmentCandidate.objects.count()
        first, second = self.start()
        self.assertNotIn('registration_required', first)
        form = self.public.get(self.session_url)
        self.assertEqual(form.status_code, 200)
        self.assertEqual(form.data['kind'], 'pre_onboarding')
        self.assertEqual(form.data['position'], '')
        self.assertEqual(form.data['data']['contact'], {})
        saved = self.public.post(self.session_url, {'action': 'save', 'revision': 0, 'data': self.data()}, format='json')
        self.assertEqual(saved.status_code, 200, saved.data)
        self.public.credentials(HTTP_AUTHORIZATION=f"Bearer {second['session']}")
        self.assertEqual(self.public.get(self.session_url).data['data']['contact'], {})
        self.assertEqual(RecruitmentCandidate.objects.count(), before)
        self.assertEqual(len(getattr(mail, 'outbox', [])), 0)

    def test_shared_link_submits_without_an_email_code(self):
        first, _ = self.start()
        # A shared link opens a blank form and HR reviews every submission: no code is involved.
        self.assertEqual(self.public.post(self.session_url, {'action': 'send_code', 'email': 'new@example.test'}, format='json').status_code, 400)
        submitted = self.public.post(self.session_url, {'action': 'submit', 'revision': 0, 'data': self.data()}, format='json')
        self.assertEqual(submitted.status_code, 200, submitted.data)
        self.assertEqual(len(getattr(mail, 'outbox', [])), 0)
        invitation = RecruitmentFormInvitation.objects.get(token_hash=hashlib.sha256(first['token'].encode()).hexdigest())
        self.assertEqual((invitation.state, invitation.recipient), ('submitted', 'new@example.test'))
        self.assertIsNone(invitation.opening_id)
        self.assertEqual(invitation.candidate.name, 'New Applicant')

    def test_correction_emails_a_new_private_link_that_opens_without_a_code(self):
        first, _ = self.start()
        self.public.post(self.session_url, {'action': 'submit', 'revision': 0, 'data': self.data()}, format='json')
        invitation = RecruitmentFormInvitation.objects.get(token_hash=hashlib.sha256(first['token'].encode()).hexdigest())
        invitation.candidate.interview_outcome = 'suitable'; invitation.candidate.save()
        review = f'/api/v1/hr/recruitment-forms/{invitation.pk}/review/'
        corrected = self.hr_client.post(review, {'action': 'correction', 'version': 1, 'note': 'Please check the phone number.'}, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.assertEqual(corrected.data['correction_email'], 'sent')
        self.assertEqual(mail.outbox[-1].to, ['new@example.test'])
        self.assertIn('Please check the phone number.', mail.outbox[-1].body)
        link = corrected.data['correction_link']
        self.assertIn(link, mail.outbox[-1].body)
        # The old private link and the open session no longer work; the new link opens directly.
        self.assertEqual(self.public.get(self.session_url).status_code, 403)
        self.assertEqual(self.public.post('/api/v1/candidate-forms/access/', {'token': first['token']}, format='json').status_code, 403)
        reopened = self.public.post('/api/v1/candidate-forms/access/', {'token': link.split('#invite=')[1]}, format='json')
        self.assertIn('session', reopened.data)
        self.public.credentials(HTTP_AUTHORIZATION=f"Bearer {reopened.data['session']}")
        form = self.public.get(self.session_url).data
        self.assertEqual((form['state'], form['correction_note']), ('correction_requested', 'Please check the phone number.'))
        resubmitted = self.public.post(self.session_url, {'action': 'submit', 'revision': form['revision'], 'data': self.data()}, format='json')
        self.assertEqual(resubmitted.status_code, 200, resubmitted.data)
        verified = self.hr_client.post(review, {'action': 'verify', 'version': 2}, format='json')
        self.assertEqual(verified.status_code, 200, verified.data)

    def test_failed_correction_email_still_gives_hr_the_link(self):
        first, _ = self.start()
        self.public.post(self.session_url, {'action': 'submit', 'revision': 0, 'data': self.data()}, format='json')
        invitation = RecruitmentFormInvitation.objects.get(token_hash=hashlib.sha256(first['token'].encode()).hexdigest())
        with patch('apps.hr_core.recruitment_forms.send_email', side_effect=RuntimeError('smtp down')):
            corrected = self.hr_client.post(f'/api/v1/hr/recruitment-forms/{invitation.pk}/review/',
                                            {'action': 'correction', 'version': 1, 'note': 'Fix it'}, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.data)
        self.assertEqual(corrected.data['correction_email'], 'failed')
        self.assertIn('#invite=', corrected.data['correction_link'])
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, 'correction_requested')

    def test_submitted_form_reaches_onboarding_and_can_be_verified_there(self):
        from apps.notifications.models import Notification
        queue = '/api/v1/hr/recruitment-forms/pre-onboarding/'
        self.candidate.email = 'NEW@example.test'; self.candidate.save()
        self.start()
        self.assertEqual(self.hr_client.get(queue).data, {'forms': [], 'started': 0})
        self.public.post(self.session_url, {'action': 'save', 'revision': 0, 'data': self.data()}, format='json')
        self.assertEqual(self.hr_client.get(queue).data, {'forms': [], 'started': 1})
        with self.captureOnCommitCallbacks(execute=True):
            self.public.post(self.session_url, {'action': 'submit', 'revision': 1, 'data': self.data()}, format='json')
        response = self.hr_client.get(queue)
        self.assertEqual((response.status_code, response.data['started']), (200, 0))
        row, = response.data['forms']
        self.assertEqual((row['name'], row['state'], row['can_convert']), ('New Applicant', 'submitted', False))
        self.assertEqual(row['also_registered'], [f'CAN-{self.candidate.pk:04d}'])
        person = RecruitmentCandidate.objects.get(pk=row['candidate'])
        self.assertEqual(person.status, 'Pending docs')
        self.assertTrue(Notification.objects.filter(action_url=f'/hr/onboarding?form={person.pk}').exists())
        # The interview rule still applies; once HR records it the form verifies and the person can be hired.
        review = f"/api/v1/hr/recruitment-forms/{row['invitation']}/review/"
        self.assertEqual(self.hr_client.get(review).data['interview_outcome'], '')
        self.assertEqual(self.hr_client.post(review, {'action': 'verify', 'version': 1}, format='json').status_code, 400)
        self.assertEqual(self.hr_client.patch(f'/api/v1/hr/recruitment-candidates/{person.pk}/', {'interview_outcome': 'suitable'}, format='json').status_code, 200)
        self.assertEqual(self.hr_client.post(review, {'action': 'verify', 'version': 1}, format='json').status_code, 200)
        row, = self.hr_client.get(queue).data['forms']
        self.assertEqual((row['state'], row['can_convert']), ('verified', True))
        person.refresh_from_db(); person.status = 'Rejected'; person.save()
        self.assertEqual(self.hr_client.get(queue).data['forms'], [])

    def test_pre_onboarding_list_is_for_hr_only(self):
        from rest_framework.test import APIClient
        other = APIClient(); other.force_authenticate(self.other)
        for client in (other, APIClient()):
            self.assertIn(client.get('/api/v1/hr/recruitment-forms/pre-onboarding/').status_code, (401, 403))

    def test_expired_form_refuses_every_action_and_sends_no_mail(self):
        self.start()
        RecruitmentFormInvitation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        result = self.public.post(self.session_url, {'action': 'send_code', 'email': 'new@example.test'}, format='json')
        self.assertEqual(result.status_code, 403)
        self.assertEqual(len(getattr(mail, 'outbox', [])), 0)

    def test_migration_retains_legacy_proof_without_verifying_blank_new_drafts(self):
        from importlib import import_module
        from django.apps import apps
        self.start()
        legacy = RecruitmentFormInvitation.objects.create(kind='pre_onboarding', owner=self.hr,
            recipient='known@example.test', session_hash='legacy-otp-session', token_hash='legacy-proof',
            expires_at=timezone.now() + timedelta(days=1))
        unconfirmed = RecruitmentFormInvitation.objects.create(kind='pre_onboarding', owner=self.hr,
            recipient='unconfirmed@example.test', token_hash='not-yet-verified', expires_at=legacy.expires_at)
        migration = import_module('apps.hr_core.migrations.0022_pre_onboarding_verified_email')
        migration.retain_verified_sessions(apps, Mock(connection=Mock(alias='default')))
        legacy.refresh_from_db(); unconfirmed.refresh_from_db()
        self.assertEqual(legacy.verified_email, legacy.recipient)
        self.assertEqual(unconfirmed.verified_email, '')
        self.assertFalse(RecruitmentFormInvitation.objects.filter(recipient='').exclude(verified_email='').exists())
