"""Open positions: places filled, urgency and the next step."""
from datetime import timedelta

from django.utils import timezone

from apps.core.models import Enquiry
from apps.hr_core import tests_candidate_conversion as conversion
from apps.hr_core.models import RecruitmentCandidate, RecruitmentOpening

BASE = '/api/v1/hr/recruitment-openings/'


class OpeningProgressTests(conversion.CandidateConversionTests):
    def setUp(self):
        super().setUp()
        self.today = timezone.localdate()
        self.opening = RecruitmentOpening.objects.create(title='process engineer ', department='Engineering', positions=2)

    def progress(self):
        response = self.client.get(BASE)
        self.assertEqual(response.status_code, 200, response.data)
        return next(row for row in response.data['results'] if row['id'] == self.opening.pk)['progress']

    def set(self, status, **opening):
        RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(status=status)
        if opening:
            RecruitmentOpening.objects.filter(pk=self.opening.pk).update(**opening)
        return self.progress()

    def test_next_step_follows_the_furthest_candidate(self):
        for status, words, group in (('Applied', 'Review Amira', 'new'), ('Shortlisted', 'Arrange the interview', 'shortlisted'),
                                     ('Interview', 'Record the interview', 'interview'), ('Offer Sent', 'answer to the offer', 'offer'),
                                     ('Offer Accepted', 'Convert Amira', 'offer')):
            progress = self.set(status)
            self.assertIn(words, progress['next_step'])
            self.assertEqual((progress['next_candidate'], progress['stages'][group]), (self.candidate.pk, 1), status)
        progress = self.set('Rejected')
        self.assertEqual((progress['next_action'], progress['out']), ('link', 1))

    def test_urgency(self):
        soon = self.today + timedelta(days=10)
        self.assertEqual(self.set('Applied')['health'], 'on_track')
        progress = self.set('Applied', target_join_date=soon)
        self.assertEqual((progress['health'], progress['days_left']), ('risk', 10))
        self.assertIn('2 places', progress['reason'])
        self.assertEqual(self.set('Offer Accepted', positions=1)['health'], 'on_track')
        self.assertEqual(self.set('Offer Accepted', target_join_date=self.today - timedelta(days=1))['health'], 'overdue')
        long_ago = timezone.now() - timedelta(days=20)
        self.assertEqual(self.set('Rejected', target_join_date=None, created_at=long_ago)['health'], 'risk')
        self.assertEqual(self.set('Applied', is_open=False)['health'], 'closed')

    def test_only_hires_after_opening_fill_it(self):
        self.set('Selected', positions=1)
        self.assertEqual(self.client.post(conversion.CREATE, self.payload(), format='json').status_code, 201)
        progress = self.progress()
        self.assertEqual((progress['filled'], progress['remaining'], progress['health'], progress['next_action']),
                         (1, 0, 'filled', 'close'))
        RecruitmentOpening.objects.filter(pk=self.opening.pk).update(created_at=timezone.now() + timedelta(minutes=5))
        self.assertEqual(self.progress()['filled'], 0)

    def test_details_can_be_edited_but_not_an_approved_headcount(self):
        url = f'{BASE}{self.opening.pk}/'
        saved = self.client.patch(url, {'positions': 3, 'target_join_date': str(self.today), 'hiring_manager': 'Lead'}, format='json')
        self.assertEqual((saved.status_code, saved.data['progress']['needed']), (200, 3))
        self.assertEqual(self.client.patch(url, {'positions': 0}, format='json').status_code, 400)
        request = Enquiry.objects.create(name='Requester', email='r@example.test', subject='Staff', message='Staff')
        RecruitmentOpening.objects.filter(pk=self.opening.pk).update(requisition=request)
        self.assertEqual(self.client.patch(url, {'positions': 4}, format='json').status_code, 400)
        self.assertEqual(self.client.patch(url, {'positions': 3, 'hiring_manager': 'Other'}, format='json').status_code, 200)

    def test_same_title_is_flagged_and_the_list_reads_candidates_once(self):
        self.assertFalse(self.progress()['same_title'])
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        with CaptureQueriesContext(connection) as before:
            self.client.get(BASE)
        for number in range(6):
            RecruitmentOpening.objects.create(title=f'Other {number}', department='Engineering')
        with CaptureQueriesContext(connection) as after:
            self.client.get(BASE)
        self.assertEqual(len(before), len(after))
        RecruitmentOpening.objects.create(title='Process Engineer', department='Engineering')
        self.assertTrue(self.progress()['same_title'])


# The inherited conversion tests already run in their own module.
for _name in [name for name in dir(conversion.CandidateConversionTests) if name.startswith('test_')]:
    setattr(OpeningProgressTests, _name, None)
