"""KPI targets: empty data, Dubai period edges, permissions, and figures that equal their lists."""
from datetime import date, datetime, timedelta, timezone as utc
from unittest import SkipTest
from unittest.mock import patch
import json

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.test import APIRequestFactory, force_authenticate

if not apps.is_installed('apps.activity'):
    raise SkipTest('Run with --settings=config.settings_work_hub_test: the activity log is required.')

from apps.activity.models import SystemActivity  # noqa: E402
from apps.hr_core.models import EmployeeMaster  # noqa: E402
from apps.rbac.action_policy import operation_action  # noqa: E402
from apps.rbac.ai_champion_models import ActivityEvent  # noqa: E402
from apps.rbac.ai_champion_views import AIChampionViewSet  # noqa: E402
from apps.rbac.ai_kpi_insights import forecast, kpi_facts, kpi_forecasts, unverified_numbers  # noqa: E402
from apps.rbac.ai_kpi_service import kpi_records, kpi_report, month_bounds, recent_months, record_training, void_training  # noqa: E402
from apps.rbac.ai_outcome_models import AIOutcomeEvidence  # noqa: E402
from apps.rbac.ai_training_models import RadaiTrainingCompletion  # noqa: E402
from apps.rbac.models import AuditLog, Module, Organization, Role, UserProfile  # noqa: E402
from apps.timesheet.models import ValueFrameEntry, ValueFrameImport  # noqa: E402

NOW = datetime(2026, 12, 16, 10, 0, tzinfo=utc.utc)


class PeriodTests(SimpleTestCase):
    def test_months_follow_dubai_time(self):
        start, end = month_bounds(2026, 12)
        self.assertEqual(start.astimezone(utc.utc), datetime(2026, 11, 30, 20, tzinfo=utc.utc))
        self.assertEqual(end.astimezone(utc.utc), datetime(2026, 12, 31, 20, tzinfo=utc.utc))
        # 31 December 20:30 UTC is already January in Dubai.
        self.assertEqual(recent_months(datetime(2026, 12, 31, 20, 30, tzinfo=utc.utc))[-1], (2027, 1))
        self.assertEqual(recent_months(datetime(2027, 1, 5, tzinfo=utc.utc)),
                         [(2026, 8), (2026, 9), (2026, 10), (2026, 11), (2026, 12), (2027, 1)])

    def test_writes_have_an_action_policy(self):
        from types import SimpleNamespace as Fake
        for name in ('outcomes', 'radai_training', 'kpi_ask'):
            self.assertEqual(operation_action(Fake(method='POST'), Fake(action=name)), 'create')
            self.assertEqual(operation_action(Fake(method='PATCH'), Fake(action=name)), 'update')


class KpiTests(TestCase):
    def setUp(self):
        cache.clear()  # finished months are kept for a day
        self.rad = Organization.objects.get_or_create(code='REJ_UAE', defaults={'name': 'Rejlers Abu Dhabi'})[0]
        self.rin = Organization.objects.get_or_create(code='REJ_RIN', defaults={'name': 'Rejlers India (RIN)'})[0]
        self.admin_role = Role.objects.get_or_create(code='admin', defaults={'name': 'Admin', 'level': 2})[0]
        self.root = get_user_model().objects.create_user(username='kpi_root', email='root@example.test', is_superuser=True)
        self.module = Module.objects.create(code='kpi_module', name='Sample tool')
        EmployeeMaster.objects.all().delete()

    def person(self, number, org=None, status='active', account=True, department='Delivery, Process', branch='RAD', joined=date(2020, 1, 1)):
        user = None
        if account:
            user = get_user_model().objects.create_user(username=f'kpi{number}', email=f'kpi{number}@example.test')
            profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': org or self.rad})
            UserProfile.objects.filter(pk=profile.pk).update(organization=org or self.rad)
            EmployeeMaster.objects.filter(user=user).delete()
            user = get_user_model().objects.get(pk=user.pk)
        return EmployeeMaster.objects.create(employee_number=f'K{number}', employee_code=f'K{number}', emp_code=f'K{number}', user=user,
            first_name=f'Sample{number:02d}', last_name='Person', department=department, branch=branch, join_date=joined, employment_status=status)

    def request_at(self, person, when):
        SystemActivity.objects.create(user=person.user, activity_type='api_request', category='api', description='Synthetic', timestamp=when)

    def evidence(self, ref, when, measurement='measured', status='approved', before=120, after=60, org=None):
        return AIOutcomeEvidence.objects.create(organization=org or self.rad, submitted_by=self.root, reviewed_by=self.root, module=self.module,
            title=f'Task {ref}', task_reference=ref, evidence_url='https://example.test/e', comparison='Same scope and quality.', created_at=when,
            baseline_minutes=before, ai_minutes=after, review_minutes=0, rework_minutes=0, measurement=measurement, status=status)

    def worked(self, month, *rows, last=None):
        start = date(2026, month, 1)
        item = ValueFrameImport.objects.create(period_start=start, period_end=last or month_bounds(2026, month)[1].date() - timedelta(days=1), file_name='s.xlsx', file_sha256='0')
        for code, hours, invoiced in rows:
            ValueFrameEntry.objects.create(vf_import=item, employee_code=code, employee_name=f'Sample {code}', normal_hours=hours, invoicing_hours=invoiced)

    def call(self, method, user, data=None, action='kpis'):
        factory = getattr(APIRequestFactory(), method)
        request = factory('/x/', data or {}) if method == 'get' else factory('/x/', data, format='json')
        force_authenticate(request, user=user)
        return AIChampionViewSet.as_view({method: action})(request)

    def admin(self, person):
        person.user.rbac_profile.roles.add(self.admin_role)
        return get_user_model().objects.get(pk=person.user_id)

    def test_empty_database_reports_no_values(self):
        data = kpi_report(self.root, now=NOW)
        self.assertEqual([data[k]['state'] for k in ('active_users', 'released_hours', 'trained')], ['no_records'] * 3)
        self.assertEqual([data[k]['value'] for k in ('active_users', 'released_hours', 'trained')], [None] * 3)
        self.assertEqual(data['engineering']['cost_per_hour']['state'], 'no_records')
        self.assertEqual(data['engineering']['efficiency']['state'], 'no_records')
        self.assertTrue(all(row['value'] is None for row in data['trained']['trend'] + data['released_hours']['trend']))

    def test_active_users_count_both_sources_and_equal_their_lists(self):
        people = [self.person(n) for n in range(1, 5)]
        self.person(5, account=False)
        self.person(6, status='probation')
        # People without a usable account are outside every staff count, even with recorded activity.
        disabled, suspended, removed = self.person(9), self.person(10), self.person(11)
        get_user_model().objects.filter(pk=disabled.user_id).update(is_active=False)
        UserProfile.objects.filter(user=suspended.user).update(status='suspended')
        UserProfile.objects.filter(user=removed.user).update(is_deleted=True)
        for person in (disabled, suspended, removed):
            self.request_at(person, NOW - timedelta(days=1))
        for number, status in ((7, 'exited'), (8, 'suspended')):
            self.request_at(self.person(number, status=status), NOW - timedelta(days=1))
        self.request_at(people[0], NOW - timedelta(days=30))                          # on the edge: counts
        self.request_at(people[1], NOW - timedelta(days=30, seconds=1))               # just outside
        ActivityEvent.objects.create(user=people[2].user, application='x', timestamp=NOW - timedelta(days=2))
        self.request_at(people[2], NOW - timedelta(days=40))
        self.request_at(people[3], NOW + timedelta(minutes=1))                        # future rows never count
        kpi = kpi_report(self.root, now=NOW)['active_users']
        self.assertEqual((kpi['numerator'], kpi['denominator'], kpi['value']), (2, 5, 40.0))
        self.assertEqual((kpi['target_count'], kpi['gap_count']), (4, 2))
        counts = {s: kpi_records(self.root, None, 'active', state=s, now=NOW)['count'] for s in ('', 'yes', 'no')}
        self.assertEqual(counts, {'': 5, 'yes': 2, 'no': 3})
        rows = kpi_records(self.root, None, 'active', now=NOW)['results']
        self.assertEqual(sum(r['active'] for r in rows), 2)
        # The list discloses a day only, never pages or times.
        self.assertEqual(set(rows[0]), {'id', 'name', 'department', 'active', 'last_active'})

    def test_active_users_take_the_same_number_of_queries_for_any_number_of_staff(self):
        def queries():
            cache.clear()
            with CaptureQueriesContext(connection) as seen:
                kpi_report(self.root, now=NOW)
                kpi_records(self.root, None, 'active', now=NOW)
            # No search of the log may be repeated per person: that never finished on the live activity log.
            self.assertFalse([q for q in seen.captured_queries if 'system_activity' in q['sql'] and q['sql'].count('SELECT') > 1])
            return len(seen)
        self.request_at(self.person(1), NOW - timedelta(days=200))
        before = queries()
        for number in range(2, 9):
            self.request_at(self.person(number), NOW - timedelta(days=number))
        self.assertEqual(queries(), before)

    def test_the_figures_do_not_wait_for_ai_providers(self):
        with patch('apps.rbac.ai_kpi_insights.ask_models', side_effect=AssertionError('must not be called')):
            self.assertIn(self.call('get', self.root).data['ai_available'], (True, False))

    def test_active_trend_is_blank_before_recording_began(self):
        one, two = self.person(1), self.person(2, joined=date(2026, 11, 15))
        self.request_at(one, datetime(2026, 9, 25, tzinfo=utc.utc))
        self.request_at(one, datetime(2026, 10, 31, 19, 59, tzinfo=utc.utc))          # 23:59 on 31 October in Dubai
        self.request_at(two, datetime(2026, 11, 30, 20, 0, tzinfo=utc.utc))           # 1 December in Dubai
        trend = {r['month']: r for r in kpi_report(self.root, now=NOW)['active_users']['trend']}
        self.assertIsNone(trend['2026-09']['value'])                                  # window starts before the first record
        self.assertEqual((trend['2026-10']['numerator'], trend['2026-10']['denominator']), (1, 1))
        self.assertEqual((trend['2026-11']['numerator'], trend['2026-11']['denominator']), (0, 2))
        self.assertTrue(trend['2026-12']['partial'])

    def test_released_hours_use_only_approved_measured_delivery_months(self):
        self.person(1)
        self.person(2, department='Finance')
        self.person(3, status='exited')
        inside, edge = datetime(2026, 10, 10, tzinfo=utc.utc), datetime(2026, 10, 31, 20, 0, tzinfo=utc.utc)
        self.worked(10, ('K1', 100, 80), ('K2', 500, 0), ('K3', 60, 40), ('UNKNOWN', 900, 900))
        self.evidence('a', inside, before=300, after=60)
        self.evidence('b', inside, before=60, after=120)                               # slower with AI: reduces the total
        self.evidence('c', inside, measurement='self_reported', before=600, after=0)
        self.evidence('d', inside, status='pending')
        self.evidence('e', inside, status='rejected')
        self.evidence('f', edge)                                                       # November in Dubai
        kpi = kpi_report(self.root, now=NOW)['released_hours']
        self.assertEqual((kpi['month'], kpi['numerator'], kpi['denominator'], kpi['value']), ('2026-10', 3.0, 160.0, 1.88))
        self.assertEqual((kpi['target_hours'], kpi['gap_hours']), (8.0, 5.0))
        self.assertEqual((kpi['estimated_hours'], kpi['estimated_records'], kpi['pending_records']), (10.0, 1, 1))
        for state, count, hours in (('', 2, 3.0), ('estimated', 1, 10.0)):
            listing = kpi_records(self.root, None, 'released', state=state, month='2026-10')
            self.assertEqual((listing['count'], listing['total_hours']), (count, hours))
        worked = kpi_records(self.root, None, 'worked', month='2026-10')
        self.assertEqual((worked['count'], worked['total_hours']), (2, 160.0))
        efficiency = kpi_report(self.root, now=NOW)['engineering']['efficiency']
        self.assertEqual((efficiency['value'], efficiency['numerator']), (75.0, 120.0))

    def test_released_hours_without_the_worked_hours_show_no_percentage(self):
        self.person(1)
        self.worked(11, ('K1', 100, 80), last=date(2026, 11, 20))                      # not a full month
        self.evidence('a', NOW - timedelta(days=1))
        kpi = kpi_report(self.root, now=NOW)['released_hours']
        self.assertEqual((kpi['state'], kpi['value'], kpi['numerator'], kpi['target_hours']), ('no_worked_hours', None, 1.0, None))

    def test_target_mismatch_uses_real_delivery_headcount(self):
        for n in range(1, 21):
            self.person(n)
        self.assertEqual(kpi_report(self.root, now=NOW)['released_hours']['headcount_fte'], 1.0)

    def test_training_record_void_and_lists_agree(self):
        one, two, gone = self.person(1), self.person(2), self.person(3, status='exited')
        payload = {'employees': [str(one.pk)], 'completed_on': '2026-11-30', 'evidence': 'Attendance sheet'}
        self.assertEqual(record_training(payload, self.root), {'recorded': 1})
        for bad in (payload, {**payload, 'employees': [str(gone.pk)]}, {**payload, 'employees': [str(two.pk)], 'completed_on': '2999-01-01'},
                    {**payload, 'employees': [str(two.pk)], 'evidence': ''}, {**payload, 'employees': []}):
            with self.assertRaises(ValidationError):
                record_training(bad, self.root)
        kpi = kpi_report(self.root, now=NOW)['trained']
        self.assertEqual((kpi['numerator'], kpi['denominator'], kpi['value'], kpi['gap_count']), (1, 2, 50.0, 1))
        self.assertEqual([r['numerator'] for r in kpi['trend']], [0, 0, 0, 0, 1, 1])
        self.assertEqual([kpi_records(self.root, None, 'trained', state=s)['count'] for s in ('yes', 'no')], [1, 1])
        record = kpi_records(self.root, None, 'trained', state='yes')['results'][0]['training']['id']
        void_training({'id': record, 'reason': 'Wrong person'}, self.root)
        with self.assertRaises(ValidationError):
            void_training({'id': record, 'reason': 'Wrong person'}, self.root)
        self.assertEqual(kpi_report(self.root, now=NOW)['trained']['state'], 'no_records')
        record_training(payload, self.root)
        self.assertEqual(RadaiTrainingCompletion.objects.count(), 2)                   # the voided row is kept
        self.assertEqual(AuditLog.objects.filter(resource_type='RadaiTrainingCompletion').count(), 3)

    def test_leavers_drop_out_of_the_trained_count(self):
        one = self.person(1)
        self.person(2)
        record_training({'employees': [str(one.pk)], 'completed_on': '2026-11-30', 'evidence': 'Attendance sheet'}, self.root)
        EmployeeMaster.objects.filter(pk=one.pk).update(employment_status='exited')
        self.assertEqual(kpi_report(self.root, now=NOW)['trained']['numerator'], 0)

    def test_permissions_and_organization_scope(self):
        plain, mine = self.person(1), self.person(2)
        theirs = self.person(3, org=self.rin, branch='RIN')
        self.person(4, account=False, branch='')
        self.person(5, account=False, branch='RIN')
        self.evidence('other', NOW, org=self.rin)
        admin = self.admin(mine)
        for method, action in (('get', 'kpis'), ('get', 'kpi_records'), ('post', 'radai_training'), ('patch', 'radai_training')):
            self.assertEqual(self.call(method, plain.user, {}, action).status_code, 403)
        self.assertEqual(self.call('get', admin).data['active_users']['denominator'], 2)
        self.assertEqual(self.call('get', self.root).data['active_users']['denominator'], 3)
        self.assertEqual(self.call('get', admin).data['released_hours']['state'], 'no_records')
        names = [r['name'] for r in self.call('get', admin, {'kind': 'active'}, 'kpi_records').data['results']]
        self.assertNotIn('Sample03 Person', names)
        denied = self.call('post', admin, {'employees': [str(theirs.pk)], 'completed_on': '2026-11-01', 'evidence': 'Attendance'}, 'radai_training')
        self.assertEqual(denied.status_code, 400)
        self.assertEqual(self.call('get', admin).data['engineering']['cost_per_hour']['state'], 'restricted')
        self.assertEqual(self.call('get', admin, {'kind': 'cost'}, 'kpi_records').status_code, 403)
        self.assertEqual(self.call('get', self.root, {'kind': 'active', 'month': '2026-13'}, 'kpi_records').status_code, 400)

    def test_worked_hours_per_person_need_the_attendance_permission(self):
        person = self.person(1)
        with self.assertRaises(PermissionDenied):
            kpi_records(person.user, None, 'worked', month='2026-10')
        self.assertEqual(kpi_report(person.user, now=NOW)['engineering']['efficiency']['state'], 'restricted')

    def test_search_department_and_pages(self):
        for n in range(1, 13):
            self.person(n, department='Finance' if n == 12 else 'Delivery')
        self.assertEqual(kpi_records(self.root, None, 'active', department='delivery')['count'], 11)
        self.assertEqual(kpi_records(self.root, None, 'active', search='sample12')['count'], 1)
        self.assertEqual(len(kpi_records(self.root, None, 'trained', page=2)['results']), 2)

    # Forecast and AI explanations
    def full_report(self):
        report = kpi_report(self.root, now=NOW)
        report['forecast'] = kpi_forecasts(report)
        return report

    def ask(self, user, *replies, question='Where am I behind?'):
        """Each reply is an answer text or an exception, one per approved model."""
        models = [{'provider': p, 'model_id': f'{p}-model'} for p in ('openai', 'anthropic', 'gemini')][:len(replies)]
        results = [r if isinstance(r, Exception) else {'answer': r, 'token_usage': {'input_tokens': 10, 'output_tokens': 5}} for r in replies]
        with patch('apps.rbac.ai_kpi_insights.ask_models', return_value=models), \
                patch('apps.core.ai_workspace_views.note_provider_failure'), \
                patch('apps.pid_checker_v2.services.radai_chat.answer_question', side_effect=results) as answer:
            response = self.call('post', user, {'question': question, 'department': 'all'}, action='kpi_ask')
        return response, answer

    def test_empty_database_has_no_forecast(self):
        for key in ('active', 'released', 'trained'):
            row = self.full_report()['forecast'][key]
            self.assertEqual((row['state'], row['months'], row['reach_month']), ('not_enough', [], None))

    def test_released_forecast_starts_from_the_last_complete_month(self):
        self.person(1)
        for month, before in ((9, 120), (10, 180), (11, 240)):
            self.worked(month, ('K1', 100, 50))
            self.evidence(str(month), datetime(2026, month, 10, tzinfo=utc.utc), before=before)
        row = self.full_report()['forecast']['released']
        self.assertEqual((row['state'], row['start_month'], row['start'], row['monthly_change'], row['reach_month']), ('ready', '2026-11', 3.0, 1.0, '2027-01'))
        self.assertEqual(row['months'][0], {'month': '2026-12', 'value': 4.0, 'low': 4.0, 'high': 4.0})

    def test_ai_receives_totals_only_and_failures_are_not_hidden(self):
        person = self.person(1)
        self.request_at(person, NOW - timedelta(days=1))
        self.worked(11, ('K1', 100, 87))
        answer = json.dumps({'summary': 'You are at 100% of 70%.', 'points': ['Reach 43 more people.'], 'actions': ['Record training.']})
        # The first provider is out of credit and the second adds a code fence: the answer still arrives.
        response, create = self.ask(self.root, RuntimeError('no credits'), f'```json\n{answer}\n```', question='Ask about someone@example.test')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['unverified'], response.data['model']), ([43.0], 'anthropic-model'))
        sent = json.dumps(create.call_args.kwargs)
        for private in ('Sample01', 'K1', 'example.test', 'efficiency', 'cost_per_hour', '87'):
            self.assertNotIn(private, sent)
        for replies in ([], [RuntimeError('secret detail')], ['not json', '{}']):
            failed, _ = self.ask(self.root, *replies)
            self.assertEqual(failed.status_code, 503)
            self.assertNotIn('secret', str(failed.data))

    def test_only_administrators_can_ask(self):
        response, create = self.ask(self.person(1).user, '{}')
        self.assertEqual(response.status_code, 403)
        create.assert_not_called()


class ForecastTests(SimpleTestCase):
    def test_average_change_range_and_target_month(self):
        row = forecast([10, 20, 40], '2026-11', 40, 70, 6)
        self.assertEqual((row['monthly_change'], row['reach_month'], row['needed_per_month']), (15.0, '2027-01', 5.0))
        self.assertEqual(row['months'][0], {'month': '2026-12', 'value': 55.0, 'low': 50.0, 'high': 60.0})
        self.assertEqual(row['months'][-1]['value'], 100)

    def test_falling_use_slows_down_and_never_reaches_the_target(self):
        row = forecast([40, 20, 15], '2026-12', 16, 70, 6)
        self.assertIsNone(row['reach_month'])
        self.assertEqual(row['months'][0], {'month': '2027-01', 'value': 9.8, 'low': 8.0, 'high': 12.0})
        self.assertGreater(row['months'][-1]['value'], 0)
        self.assertEqual(forecast([4, 1, 0], '2026-12', 0, 70, 6)['months'][0]['value'], 0)

    def test_two_months_are_not_enough(self):
        self.assertEqual(forecast([10, 20], '2026-12', 20, 70, 6)['state'], 'not_enough')

    def test_number_check_allows_rounding_and_dates(self):
        facts = {'value': 6.36, 'date': '2027-06-30', 'staff': 1240}
        self.assertEqual(unverified_numbers('6.4% or 6%, 1,240 staff by 30 June 2027, but 55 left', facts), [55.0])
