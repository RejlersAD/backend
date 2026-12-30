"""Joining documents on the pre-onboarding form. Every file here is made up."""
import io
from datetime import timedelta
from unittest.mock import patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import tests_candidate_forms as fixtures
from .models import RecruitmentApplicationLink, RecruitmentFormAttachment, RecruitmentFormInvitation, RecruitmentFormSubmission
from .tests_pre_onboarding_direct import DirectPreOnboardingTests

UPLOADS = '/api/v1/candidate-forms/uploads/'
QUEUE = '/api/v1/hr/recruitment-forms/pre-onboarding/'


def pdf(encrypted=False):
    import pymupdf
    document = pymupdf.open()
    document.new_page().insert_text((72, 72), 'SPECIMEN - not a real document')
    options = {'encryption': pymupdf.PDF_ENCRYPT_AES_256, 'user_pw': 'x', 'owner_pw': 'y'} if encrypted else {}
    return document.tobytes(**options)


@override_settings(ROOT_URLCONF='apps.hr_core.tests_candidate_forms', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class JoiningDocumentTests(TestCase):
    setUp = fixtures.CandidateFormsTests.setUp
    start = DirectPreOnboardingTests.start

    def data(self, **documents):
        return {**DirectPreOnboardingTests.data(self), 'documents': documents}

    def upload(self, kind='passport', name='specimen.pdf', content=None, client=None):
        return (client or self.public).post(UPLOADS, {'kind': kind, 'file': SimpleUploadedFile(name, content or pdf())}, format='multipart')

    def submit(self, revision=0, **documents):
        return self.public.post(self.session_url, {'action': 'submit', 'revision': revision, 'data': self.data(**documents)}, format='json')

    LATER = {f'{kind}_status': 'later' for kind in ('degree', 'rejlers_cv', 'coc', 'resign', 'marksheet')}

    def submitted(self):
        """Passport attached, Emirates ID not applicable, the rest promised."""
        self.start()
        self.assertEqual(self.upload().status_code, 201)
        response = self.submit(eid_status='not_applicable', marksheet_note='Currently in India', **self.LATER)
        self.assertEqual(response.status_code, 200, response.data)
        return RecruitmentFormInvitation.objects.get(state='submitted')

    def review(self, invitation):
        return f'/api/v1/hr/recruitment-forms/{invitation.pk}/review/'

    def statuses(self, invitation):
        return {row['kind']: row['status'] for row in self.hr_client.get(self.review(invitation)).data['submissions'][0]['documents']}

    def test_every_document_needs_a_file_or_an_answer(self):
        self.start()
        refused = self.submit()
        self.assertEqual(refused.status_code, 400)
        self.assertIn('Passport', refused.data['detail'])
        self.assertNotIn('Labour card', refused.data['detail'])
        # A UAE employer makes the labour card and visa cancellation necessary.
        refused = self.submit(uae_employer=True, eid_status='later', passport_status='later', **self.LATER)
        self.assertEqual(refused.status_code, 400)
        self.assertIn('Labour card', refused.data['detail'])
        # A passport cannot be "not applicable".
        self.assertEqual(self.submit(passport_status='not_applicable').status_code, 400)
        self.assertEqual(RecruitmentFormSubmission.objects.count(), 0)

    def test_hr_sees_what_arrived_and_what_is_pending(self):
        invitation = self.submitted()
        self.assertEqual(self.statuses(invitation), {'eid': 'not_applicable', 'passport': 'received', 'degree': 'later',
            'rejlers_cv': 'later', 'labour': 'not_applicable', 'coc': 'later', 'resign': 'later', 'marksheet': 'later'})
        rows = self.hr_client.get(self.review(invitation)).data['submissions'][0]['documents']
        self.assertEqual(rows[-1]['note'], 'Currently in India')
        self.assertEqual(len(self.hr_client.get(QUEUE).data['forms'][0]['documents_pending']), 5)
        exported = self.hr_client.get(f'/api/v1/hr/recruitment-forms/{invitation.pk}/export/1/')
        from docx import Document
        text = '\n'.join(p.text for p in Document(io.BytesIO(exported.content)).paragraphs)
        self.assertIn('Semester mark sheets: To be sent later (Currently in India)', text)
        self.assertIn('Passport: Received (specimen.pdf)', text)

    def test_a_promised_document_can_be_added_after_submission(self):
        from apps.notifications.models import Notification
        invitation = self.submitted()
        before = RecruitmentFormSubmission.objects.get().data
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.upload('degree').status_code, 201)
        with self.captureOnCommitCallbacks(execute=True):
            added = self.upload('coc')
        self.assertEqual(self.statuses(invitation)['degree'], 'received')
        self.assertEqual(Notification.objects.filter(title='Candidate documents received').count(), 1)
        submission = RecruitmentFormSubmission.objects.get()
        self.assertEqual((submission.version, submission.data), (1, before))
        # HR has it now, so the candidate cannot take it back.
        self.assertEqual(self.public.delete(f"{UPLOADS}{added.data['id']}/").status_code, 400)
        self.assertTrue(RecruitmentFormAttachment.objects.filter(pk=added.data['id']).exists())

    def test_files_are_private_to_the_candidate_and_hr(self):
        first, second = self.start()
        file = self.upload().data
        path = f"{UPLOADS}{file['id']}/"
        self.assertEqual(self.public.get(path).status_code, 200)
        other = APIClient()
        self.assertEqual(other.get(path).status_code, 403)
        other.credentials(HTTP_AUTHORIZATION=f"Bearer {second['session']}")
        self.assertEqual(other.get(path).status_code, 404)
        self.assertEqual(other.delete(path).status_code, 404)
        invitation = RecruitmentFormInvitation.objects.get(attachments=file['id'])
        hr_path = f"/api/v1/hr/recruitment-forms/{invitation.pk}/attachments/{file['id']}/"
        self.assertEqual(self.hr_client.get(hr_path).status_code, 404)  # not before it is submitted
        self.assertEqual(self.submit(eid_status='later', **self.LATER).status_code, 200)
        opened = self.hr_client.get(hr_path)
        self.assertEqual((opened.status_code, opened['Cache-Control']), (200, 'no-store, private'))
        staff = APIClient(); staff.force_authenticate(self.other)
        for client in (staff, APIClient()):
            self.assertIn(client.get(hr_path).status_code, (401, 403))

    def test_a_mistaken_file_can_be_removed_before_submission(self):
        self.start()
        file = self.upload('eid').data
        self.assertEqual(self.public.delete(f"{UPLOADS}{file['id']}/").status_code, 204)
        self.assertEqual(self.public.get(self.session_url).data['attachments'], [])

    def test_only_safe_readable_files_and_limited_numbers(self):
        from PIL import Image
        self.start()
        for name, content in (('a.pdf', b'not a pdf'), ('a.exe', b'MZ'), ('a.jpg', b'not an image'), ('a.pdf', pdf(encrypted=True))):
            self.assertEqual(self.upload(name=name, content=content).status_code, 400, name)
        self.assertEqual(self.upload('photo').status_code, 400)
        image = io.BytesIO(); Image.new('RGB', (4000, 2000)).save(image, 'PNG')
        saved = self.upload('eid', 'front.png', image.getvalue())
        self.assertEqual((saved.status_code, saved.data['name'], saved.data['content_type']), (201, 'front.jpg', 'image/jpeg'))
        for _ in range(4):
            self.assertEqual(self.upload('eid').status_code, 201)
        self.assertEqual(self.upload('eid').status_code, 400)
        self.assertEqual(len(self.public.get(self.session_url).data['attachments']), 5)

    cv_session = fixtures.CandidateFormsTests.session
    upload_photo = fixtures.CandidateFormsTests.upload_photo
    invite = fixtures.CandidateFormsTests.invite

    def session(self, invitation):
        return self.cv_session(invitation)

    def submitted_cv(self):
        """A CV sent with a passport, mark sheets promised and the rest left unanswered."""
        created = self.invite()
        form = self.session(created)
        self.assertFalse(form['schema']['documents_required'])
        self.assertEqual(self.upload('passport').status_code, 201)
        data = {**fixtures.CandidateFormsTests.cv_data(self), 'documents': {'marksheet_status': 'later', 'marksheet_note': 'In India'}}
        response = self.public.post(self.session_url, {'action': 'submit', 'revision': 0, 'data': data}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return created, RecruitmentFormInvitation.objects.get(pk=created['id'])

    def test_cv_form_takes_documents_but_requires_none(self):
        created, invitation = self.submitted_cv()
        statuses = self.statuses(invitation)
        self.assertEqual((statuses['passport'], statuses['marksheet'], statuses['degree'], statuses['labour']),
                         ('received', 'later', 'missing', 'not_applicable'))
        # The sent CV stays closed to the candidate's own link and session.
        self.assertTrue(self.public.post(self.access, {'token': created['token']}, format='json').data['closed'])
        self.assertEqual(self.upload('degree').status_code, 409)

    def test_hr_can_reopen_a_sent_cv_for_documents_only(self):
        from apps.notifications.models import Notification
        created, invitation = self.submitted_cv()
        sent = self.hr_client.post(self.review(invitation), {'action': 'documents', 'version': 1}, format='json')
        self.assertEqual((sent.status_code, sent.data['correction_email']), (200, 'sent'), sent.data)
        self.assertIn('Semester mark sheets', mail.outbox[-1].body)
        self.assertEqual(self.public.post(self.access, {'token': created['token']}, format='json').status_code, 403)
        opened = self.public.post(self.access, {'token': sent.data['correction_link'].split('#invite=')[1]}, format='json')
        self.public.credentials(HTTP_AUTHORIZATION=f"Bearer {opened.data['session']}")
        form = self.public.get(self.session_url).data
        self.assertTrue(form['documents_only'])
        self.assertEqual((set(form['data']), [file['kind'] for file in form['attachments']]), ({'documents'}, ['passport']))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.upload('marksheet').status_code, 201)
        self.assertEqual(self.statuses(invitation)['marksheet'], 'received')
        self.assertTrue(Notification.objects.filter(title='Candidate documents received', action_url='/hr/talent-acquisition').exists())
        # Nothing but documents: no new answers, CV or photo.
        self.assertEqual(self.public.post(self.session_url, {'action': 'save', 'revision': 1, 'data': {}}, format='json').status_code, 409)
        self.assertEqual(self.upload('cv').status_code, 403)
        # Asking for a corrected CV closes it again; that always needs a new link.
        self.hr_client.post(self.review(invitation), {'action': 'correction', 'version': 1, 'note': 'Update'}, format='json')
        self.assertEqual(self.upload('degree').status_code, 409)
        self.assertTrue(self.public.get(self.session_url).data['closed'])

    def test_documents_sent_with_the_cv_need_not_be_attached_again(self):
        self.start()
        self.assertEqual(self.submit(eid_status='later', passport_status='provided', **self.LATER).status_code, 200)
        invitation = RecruitmentFormInvitation.objects.get(state='submitted')
        self.assertEqual(self.statuses(invitation)['passport'], 'provided')
        self.assertNotIn('Passport', self.hr_client.get(QUEUE).data['forms'][0]['documents_pending'])

    def test_hr_can_send_a_fresh_link_for_outstanding_documents(self):
        invitation = self.submitted()
        past = timezone.now() - timedelta(days=1)
        RecruitmentApplicationLink.objects.update(expires_at=past)
        RecruitmentFormInvitation.objects.update(expires_at=past)
        self.assertEqual(self.upload('degree').status_code, 403)
        sent = self.hr_client.post(self.review(invitation), {'action': 'documents', 'version': 1}, format='json')
        self.assertEqual((sent.status_code, sent.data['correction_email'], sent.data['state']), (200, 'sent', 'submitted'), sent.data)
        body = mail.outbox[-1].body
        self.assertEqual(mail.outbox[-1].to, ['new@example.test'])
        self.assertIn('UAE attested degree certificate', body)
        self.assertNotIn('Passport', body)
        opened = self.public.post(self.access, {'token': sent.data['correction_link'].split('#invite=')[1]}, format='json')
        self.public.credentials(HTTP_AUTHORIZATION=f"Bearer {opened.data['session']}")
        self.assertEqual(self.upload('degree').status_code, 201)
        # The shared link itself stays expired, and a revoked one still blocks.
        RecruitmentApplicationLink.objects.update(revoked_at=timezone.now())
        self.assertEqual(self.upload('coc').status_code, 403)
        self.assertEqual(self.hr_client.post(self.review(invitation), {'action': 'documents', 'version': 1}, format='json').status_code, 403)
        self.assertEqual(len(mail.outbox), 1)

    def test_forms_submitted_before_documents_existed_can_be_completed(self):
        invitation = self.submitted()
        submission = invitation.submissions.get()
        submission.attachments.clear()
        old = {key: value for key, value in submission.data.items() if key != 'documents'}
        RecruitmentFormSubmission.objects.update(data=old)
        self.assertEqual(set(self.statuses(invitation).values()), {'missing'})

    def test_nothing_to_request_when_complete(self):
        invitation = self.submitted()
        with patch('apps.hr_core.recruitment_forms.outstanding', return_value=[]):
            refused = self.hr_client.post(self.review(invitation), {'action': 'documents', 'version': 1}, format='json')
        self.assertEqual(refused.status_code, 400)
        self.assertEqual(len(getattr(mail, 'outbox', [])), 0)
