"""Hiring progress: every chosen person stays visible until they have joined."""
from datetime import timedelta

from django.utils import timezone

from apps.hr_core import tests_candidate_conversion as conversion
from apps.hr_core.models import RecruitmentCandidate
from apps.onboarding.models import Checklist, OnboardingRecord

URL = '/api/v1/hr/recruitment-candidates/hiring-progress/'


class HiringProgressTests(conversion.CandidateConversionTests):
    def data(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def row(self):
        return next((row for row in self.data()['rows'] if row['id'] == self.candidate.pk), None)

    def set(self, status):
        RecruitmentCandidate.objects.filter(pk=self.candidate.pk).update(status=status)

    def hire(self, joins):
        self.set('Selected')
        response = self.client.post(conversion.CREATE, self.payload(joining_date=str(joins)), format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return OnboardingRecord.objects.get(pk=response.data['onboarding_id'])

    def test_before_hiring(self):
        self.set('Applied')
        self.assertIsNone(self.row())
        self.assertGreaterEqual(self.data()['counts']['review'], 1)
        for status, stage, action in (('Selected', 'ready', 'create'), ('Offer Accepted', 'ready', 'create'),
                                      ('Management Approval', 'offer', 'candidate'), ('Offer Sent', 'offer', 'candidate')):
            self.set(status)
            row = self.row()
            self.assertEqual((row['stage'], row['next_action'], row['onboarding']), (stage, action, None), status)
        for status in ('Offer Declined', 'Withdrew'):
            self.set(status)
            self.assertIsNone(self.row())
            self.assertEqual(self.data()['counts']['dropped'], 1)

    def test_from_conversion_to_joined(self):
        today = timezone.localdate()
        case = self.hire(today + timedelta(days=10))
        listed = self.client.get('/api/v1/onboarding/onboarding/')
        self.assertIn(case.pk, [row['id'] for row in listed.data['results']])
        row = self.row()
        self.assertEqual((row['stage'], row['onboarding']['id'], row['employee']['user_id']), ('onboarding', case.pk, case.user_id))
        case.checklist_items.all().delete()
        Checklist.objects.create(onboarding_record=case, task_name='Laptop', due_date=today - timedelta(days=1))
        Checklist.objects.create(onboarding_record=case, task_name='Contract', completed=True, due_date=today)
        row = self.row()
        self.assertEqual((row['onboarding']['tasks'], row['onboarding']['done'], row['onboarding']['overdue'], row['attention']),
                         (2, 1, 1, True))
        type(case.canonical_employee).objects.filter(pk=case.canonical_employee_id).update(join_date=today)
        self.assertEqual(self.row()['next_action'], 'joining')
        self.set('Joined')
        data = self.data()
        self.assertEqual((self.row()['stage'], data['counts']['joined'], data['counts']['onboarding']), ('joined', 1, 0))
        type(case.canonical_employee).objects.filter(pk=case.canonical_employee_id).update(join_date=today - timedelta(days=91))
        self.assertIsNone(self.row())

    def test_every_page_of_the_onboarding_list_is_complete(self):
        now = timezone.now()
        made = {OnboardingRecord.objects.create(
            employee_name=f'Person {n}', employee_email=f'p{n}@example.test', employee_id=f'P{n}', position='Engineer',
            department='Engineering', joining_date=now.date(), initiated_date=now, target_completion_date=now.date()).pk for n in range(45)}
        OnboardingRecord.objects.filter(pk__in=made).update(created_at=now)
        seen, url = [], '/api/v1/onboarding/onboarding/'
        while url:
            page = self.client.get(url).data
            seen += [row['id'] for row in page['results']]
            url = page['next']
        self.assertEqual(len(seen), len(set(seen)))
        self.assertLessEqual(made, set(seen))

    def test_people_outside_hr_are_refused(self):
        from django.contrib.auth import get_user_model
        self.client.force_authenticate(get_user_model().objects.create_user('outside2', email='outside2@example.test'))
        self.assertEqual(self.client.get(URL).status_code, 403)


# The inherited conversion tests already run in their own module.
for _name in [name for name in dir(conversion.CandidateConversionTests) if name.startswith('test_')]:
    setattr(HiringProgressTests, _name, None)
