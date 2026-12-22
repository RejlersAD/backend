"""4.7 HR Help Desk: routing, confidentiality and the HR/employee conversation."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import include, path
from django.utils import timezone
from rest_framework.test import APIClient

from apps.core.hr_help_desk import visible_enquiries
from apps.core.enquiry_workflow import process_sla_escalations, route_enquiry
from apps.core.models import Enquiry, EnquiryAttachment, EnquiryRoutingRule
from apps.notifications.models import Notification
from apps.procurement.tests.approval_fixtures import set_position
from apps.rbac.models import Module, Organization, Permission, Role, RoleModule, RolePermission, UserProfile, UserRole
from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [
    path('api/v1/hr/', include('apps.hr_core.urls')),
    path('api/v1/enquiry/', include('apps.core.urls_enquiry')),
]
secure_module_endpoints(urlpatterns)
DESK = '/api/v1/hr/help-desk/'
GENERAL = '/api/v1/enquiry/'


@override_settings(ROOT_URLCONF=__name__)
class HelpDeskTestCase(TestCase):
    """People, roles and helpers shared by the Help Desk tests."""

    def setUp(self):
        self.org, _ = Organization.objects.get_or_create(code='hr-desk', defaults={'name': 'HR desk'})
        self.hr_role = self.role('hr_desk_hr', 'hr_management')
        # Mirrors production: department heads hold the HR role and manage general enquiries.
        self.enquiry_role = self.role('hr_desk_enquiries', 'enquiry_management')
        self.hr = self.user('hana', 'HR Officer', self.hr_role)
        self.hr2 = self.user('omar', 'Human Resources Manager', self.hr_role)
        self.head = self.user('paula', 'Head of Piping', self.hr_role, self.enquiry_role)
        self.manager = self.user('ivan', 'Office Coordinator', self.enquiry_role)
        self.employee = self.user('sara', 'Engineer')
        self.colleague = self.user('john', 'Designer')
        self.admin = self.user('root', 'Systems Lead', superuser=True)
        mail.outbox.clear()

    def role(self, code, module_code):
        module, _ = Module.objects.get_or_create(code=module_code, defaults={'name': module_code})
        role = Role.objects.create(code=code, name=code, level=3)
        RoleModule.objects.create(role=role, module=module)
        for action in ('read', 'create', 'update', 'delete'):
            permission, _ = Permission.objects.get_or_create(
                code=f'{module_code}.{action}', defaults={'module': module, 'name': action, 'action': action})
            RolePermission.objects.create(role=role, permission=permission)
        return role

    def user(self, name, title, *roles, superuser=False):
        user = get_user_model().objects.create_user(
            username=name, email=f'{name}@example.test', first_name=name.title(), last_name='Test', is_superuser=superuser)
        profile, _ = UserProfile.objects.get_or_create(user=user, defaults={'organization': self.org})
        UserRole.objects.filter(user_profile=profile).delete()
        for role in roles:
            UserRole.objects.create(user_profile=profile, role=role)
        set_position(user, title)
        return user

    def api(self, user):
        client = APIClient()
        client.force_authenticate(user)
        return client

    def submit(self, user=None, **fields):
        user = user or self.employee
        response = self.api(user).post(f'{GENERAL}submit/', {
            'name': user.get_full_name(), 'email': user.email, 'phone': '12345678', 'inquiry_type': 'hr',
            'service': 'hr', 'hr_topic': 'payroll', 'subject': 'Salary question', 'message': 'My October salary looks wrong.',
            **fields})
        self.assertEqual(response.status_code, 200, response.data)
        return Enquiry.objects.latest('pk')

    def notified(self, enquiry):
        return {n.recipient_id for n in Notification.objects.filter(metadata__enquiry_id=enquiry.pk)}


class HRHelpDeskTests(HelpDeskTestCase):
    # ── Routing ─────────────────────────────────────────────────────────────
    def test_hr_enquiry_reaches_hr_queue_and_only_hr_is_notified(self):
        enquiry = self.submit()
        self.assertEqual((enquiry.department, enquiry.service, enquiry.status), ('Human Resources', 'hr_payroll', 'new'))
        self.assertEqual(self.notified(enquiry), {self.hr.pk, self.hr2.pk})
        notice = Notification.objects.filter(recipient=self.hr, metadata__enquiry_id=enquiry.pk).get()
        self.assertEqual(notice.action_url, f'/hr/help-desk/{enquiry.pk}')
        self.assertNotIn('Salary question', notice.title + notice.message)
        rows = self.api(self.hr).get(DESK).data['results']
        self.assertEqual([(r['id'], r['hr_topic_label']) for r in rows], [(enquiry.pk, 'Payroll and salary')])
        # The general mailbox never receives the confidential message; only the employee gets a receipt.
        self.assertEqual([m.to for m in mail.outbox], [[self.employee.email]])

    def test_non_hr_enquiry_keeps_its_old_route(self):
        enquiry = self.submit(inquiry_type='finance_request', service='finance_request', hr_topic='payroll')
        self.assertEqual((enquiry.department, enquiry.service), ('Finance', 'finance_request'))
        self.assertFalse(self.notified(enquiry) & {self.hr.pk, self.hr2.pk})
        self.assertEqual(self.api(self.hr).get(DESK).data['count'], 0)
        self.assertEqual(self.api(self.hr).get(f'{DESK}{enquiry.pk}/').status_code, 404)
        self.assertEqual(self.api(self.manager).get(GENERAL).data['count'], 1)
        self.assertEqual(len(mail.outbox), 2)
        self.assertIn('My October salary looks wrong.', mail.outbox[0].body)

    def test_configured_representative_is_used_only_when_allowed_to_read_hr_enquiries(self):
        rule = EnquiryRoutingRule.objects.update_or_create(inquiry_type='hr', defaults={
            'department': 'Human Resources', 'representative': self.head, 'sla_hours': 24, 'is_active': True})[0]
        # Both profiles claim to head HR; only one employee record agrees.
        UserProfile.objects.filter(user__in=[self.head, self.hr2]).update(
            department='Human Resources', job_title='Head of HR')
        self.assertIsNone(self.submit().assigned_to)
        rule.representative = self.hr2
        rule.save()
        enquiry = self.submit()
        self.assertEqual((enquiry.assigned_to, enquiry.status), (self.hr2, 'assigned'))

    def test_urgent_hr_enquiry_needs_no_separate_approval(self):
        enquiry = self.submit(urgency='urgent')
        self.assertFalse(enquiry.approval_required)
        response = self.api(self.hr).post(f'{DESK}{enquiry.pk}/resolve/', {'summary': 'Corrected.'}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_super_administrators_are_told_when_no_hr_staff_have_access(self):
        UserRole.objects.filter(user_profile__user__in=[self.hr, self.hr2]).delete()
        self.assertEqual(self.notified(self.submit()), {self.admin.pk})

    def test_older_hr_enquiries_appear_without_being_changed(self):
        old = Enquiry.objects.create(name='Old', email='old@example.test', phone='1', subject='Old matter',
                                     message='Raised before the help desk', inquiry_type='hr', service='hr',
                                     approval_required=True, approval_status='pending', status='in_progress')
        row = self.api(self.hr).get(DESK, {'topic': 'unspecified'}).data['results'][0]
        self.assertEqual((row['id'], row['hr_topic_label']), (old.pk, 'Not specified'))
        self.assertEqual(self.api(self.hr).post(f'{DESK}{old.pk}/resolve/', {'summary': 'Done'}, format='json').status_code, 200)

    # ── Confidentiality ─────────────────────────────────────────────────────
    def test_help_desk_refuses_everyone_outside_hr(self):
        enquiry = self.submit()
        for user in (None, self.employee, self.colleague, self.manager, self.head):
            client = self.api(user)
            for url in (DESK, f'{DESK}summary/', f'{DESK}{enquiry.pk}/'):
                self.assertIn(client.get(url).status_code, (401, 403), (user, url))
            self.assertIn(client.patch(f'{DESK}{enquiry.pk}/', {'status': 'spam'}, format='json').status_code, (401, 403))
            for command in ('reply', 'resolve', 'pass'):
                response = client.post(f'{DESK}{enquiry.pk}/{command}/', {'body': 'x', 'summary': 'x'}, format='json')
                self.assertIn(response.status_code, (401, 403))
        self.assertEqual(self.api(self.head).get(f'{DESK}access/').data, {'allowed': False})
        self.assertEqual(self.api(self.hr).get(f'{DESK}access/').data, {'allowed': True})
        self.assertEqual(self.api(self.admin).get(f'{DESK}{enquiry.pk}/').status_code, 200)

    def test_hr_title_without_the_hr_module_is_refused(self):
        UserRole.objects.filter(user_profile__user=self.hr).delete()
        self.assertEqual(self.api(self.hr).get(DESK).status_code, 403)

    def test_general_enquiry_managers_cannot_reach_hr_enquiries_anywhere(self):
        hr_row = self.submit()
        other = self.submit(inquiry_type='general', service='general', subject='General question', message='Where is the meeting room?')
        attachment = EnquiryAttachment.objects.create(enquiry=hr_row, original_name='slip.txt',
                                                      file=SimpleUploadedFile('slip.txt', b'private'))
        for user in (self.manager, self.head):
            client = self.api(user)
            self.assertEqual([r['id'] for r in client.get(GENERAL).data['results']], [other.pk])
            for params in ({'search': 'Salary'}, {'search': hr_row.reference}, {'inquiry_type': 'hr'},
                           {'department': 'Human Resources'}):
                self.assertEqual(client.get(GENERAL, params).data['count'], 0, params)
            stats = client.get(f'{GENERAL}stats/').data
            self.assertEqual(stats['total'], 1)
            self.assertNotIn('Human Resources', [row['name'] for row in stats['by_department']])
            self.assertNotIn(hr_row.pk, [row['id'] for row in stats['priority_items'] + stats['deadlines']])
            self.assertEqual(client.get(f'{GENERAL}{hr_row.pk}/').status_code, 404)
            self.assertEqual(client.patch(f'{GENERAL}{hr_row.pk}/', {'status': 'spam'}, format='json').status_code, 404)
            self.assertEqual(client.delete(f'{GENERAL}{hr_row.pk}/').status_code, 404)
            for command in ('respond', 'resolve', 'escalate', 'send-to-hr'):
                self.assertEqual(client.post(f'{GENERAL}{hr_row.pk}/{command}/', {'body': 'x'}, format='json').status_code, 404)
            self.assertEqual(client.get(f'{GENERAL}{hr_row.pk}/attachments/{attachment.pk}/').status_code, 404)
        self.assertEqual(self.api(self.colleague).get(f'{GENERAL}{hr_row.pk}/attachments/{attachment.pk}/').status_code, 404)
        self.assertEqual(self.api(self.colleague).get(f'{GENERAL}mine/{hr_row.pk}/').status_code, 404)
        for user in (self.hr, self.employee):
            response = self.api(user).get(f'{GENERAL}{hr_row.pk}/attachments/{attachment.pk}/')
            self.assertEqual(b''.join(response.streaming_content), b'private')

    def test_enquiry_manager_still_reads_their_own_hr_enquiry(self):
        own = self.submit(self.manager)
        attachment = EnquiryAttachment.objects.create(enquiry=own, original_name='a.txt', file=SimpleUploadedFile('a.txt', b'a'))
        self.assertEqual(self.api(self.manager).get(f'{GENERAL}mine/{own.pk}/').status_code, 200)
        response = self.api(self.manager).get(f'{GENERAL}{own.pk}/attachments/{attachment.pk}/')
        self.assertEqual(response.status_code, 200)
        response.close()

    def test_hr_enquiry_cannot_be_assigned_outside_hr(self):
        enquiry = self.submit()
        response = self.api(self.hr).patch(f'{DESK}{enquiry.pk}/', {'assigned_to': self.head.pk}, format='json')
        self.assertEqual(response.status_code, 400)
        response = self.api(self.admin).patch(f'{GENERAL}{enquiry.pk}/', {'assigned_to': self.head.pk}, format='json')
        # HR enquiries are not in the general queue at all, even for a Super Admin.
        self.assertIn(response.status_code, (400, 403, 404))
        enquiry.refresh_from_db()
        self.assertIsNone(enquiry.assigned_to)

    def test_employee_never_receives_hr_working_notes(self):
        enquiry = self.submit()
        Enquiry.objects.filter(pk=enquiry.pk).update(admin_notes='Check with payroll')
        self.api(self.hr).post(f'{DESK}{enquiry.pk}/reply/', {'body': 'Private remark', 'is_internal': True}, format='json')
        for url in (f'{GENERAL}mine/', f'{GENERAL}mine/{enquiry.pk}/'):
            body = str(self.api(self.employee).get(url).data)
            self.assertNotIn('Private remark', body)
            self.assertNotIn('Check with payroll', body)
        self.assertNotIn(self.employee.pk, self.notified(enquiry))

    # ── Main flow ───────────────────────────────────────────────────────────
    def test_hr_replies_assigns_resolves_and_employee_sees_it(self):
        enquiry = self.submit()
        hr, employee, mine = self.api(self.hr), self.api(self.employee), f'{GENERAL}mine/{enquiry.pk}/'
        data = hr.patch(f'{DESK}{enquiry.pk}/', {'assigned_to': self.hr2.pk}, format='json').data['enquiry']
        self.assertEqual((data['assigned_to']['id'], data['status']), (self.hr2.pk, 'assigned'))
        data = self.api(self.hr2).post(f'{DESK}{enquiry.pk}/reply/', {'body': 'Please send the payslip.'}, format='json').data
        self.assertEqual(data['enquiry']['status'], 'responded')
        self.assertIn('Please send the payslip.', [m['body'] for m in employee.get(mine).data['enquiry']['messages']])
        Enquiry.objects.filter(pk=enquiry.pk).update(due_at=timezone.now() - timedelta(days=2))
        before = Notification.objects.filter(recipient=self.hr2).count()
        employee.post(f'{mine}respond/', {'body': 'Here it is.'}, format='json')
        self.assertEqual(Notification.objects.filter(recipient=self.hr2).count(), before + 1)
        enquiry.refresh_from_db()
        self.assertGreater(enquiry.due_at, timezone.now())
        response = self.api(self.hr2).post(f'{DESK}{enquiry.pk}/resolve/', {'summary': 'Salary corrected.'}, format='json')
        self.assertEqual(response.data['enquiry']['status'], 'pending_confirmation')
        seen = employee.get(mine).data['enquiry']
        self.assertEqual((seen['status'], seen['resolution_summary']), ('pending_confirmation', 'Salary corrected.'))
        employee.post(f'{mine}resolution/', {'accepted': False, 'comment': 'Still wrong'}, format='json')
        self.assertEqual(hr.get(f'{DESK}{enquiry.pk}/').data['enquiry']['status'], 'reopened')
        self.api(self.hr2).post(f'{DESK}{enquiry.pk}/resolve/', {'summary': 'Now corrected.'}, format='json')
        employee.post(f'{mine}resolution/', {'accepted': True}, format='json')
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.status, 'closed')
        self.assertEqual(hr.patch(f'{DESK}{enquiry.pk}/', {'urgency': 'low'}, format='json').status_code, 400)
        self.assertEqual(hr.post(f'{DESK}{enquiry.pk}/reply/', {'body': 'x'}, format='json').status_code, 400)

    def test_first_reply_takes_ownership_of_an_unassigned_enquiry(self):
        enquiry = self.submit()
        self.api(self.hr).post(f'{DESK}{enquiry.pk}/reply/', {'body': 'On it.'}, format='json')
        enquiry.refresh_from_db()
        self.assertEqual(enquiry.assigned_to, self.hr)
        failed = self.submit()
        self.assertEqual(self.api(self.hr).post(f'{DESK}{failed.pk}/reply/', {'body': ' '}, format='json').status_code, 400)
        failed.refresh_from_db()
        self.assertIsNone(failed.assigned_to)

    def test_invalid_changes_are_rejected(self):
        enquiry = self.submit()
        for payload in ({'status': 'closed'}, {'status': 'resolved'}, {'urgency': 'now'}, {'topic': 'salary'}, {'assigned_to': 'x'}):
            self.assertEqual(self.api(self.hr).patch(f'{DESK}{enquiry.pk}/', payload, format='json').status_code, 400, payload)
        data = self.api(self.hr).patch(f'{DESK}{enquiry.pk}/', {'topic': 'leave', 'urgency': 'high'}, format='json').data['enquiry']
        self.assertEqual((data['hr_topic'], data['urgency']), ('leave', 'high'))

    def test_counts_match_filtered_lists(self):
        now = timezone.now()
        new = self.submit()
        waiting, overdue, done = self.submit(hr_topic='leave'), self.submit(hr_topic='visa', urgency='high'), self.submit()
        Enquiry.objects.filter(pk=waiting.pk).update(status='responded', first_response_at=now, assigned_to=self.hr, due_at=now - timedelta(hours=1))
        Enquiry.objects.filter(pk=overdue.pk).update(due_at=now - timedelta(hours=1))
        Enquiry.objects.filter(pk=done.pk).update(status='closed')
        self.submit(inquiry_type='general', service='general')
        client = self.api(self.hr)
        summary = client.get(f'{DESK}summary/').data
        self.assertEqual(summary['counts'], {'action': 2, 'open': 3, 'new': 2, 'unassigned': 2, 'waiting': 1, 'overdue': 1,
                                             'mine': 1, 'completed': 1, 'all': 4})
        self.assertEqual(summary['open_by_topic'], {'payroll': 1, 'leave': 1, 'visa': 1})
        self.assertEqual({person['id'] for person in summary['team']}, {self.hr.pk, self.hr2.pk})
        for view, count in summary['counts'].items():
            self.assertEqual(client.get(DESK, {'view': view}).data['count'], count, view)
        ids = lambda **params: [row['id'] for row in client.get(DESK, params).data['results']]
        self.assertEqual(ids(topic='leave'), [waiting.pk])
        self.assertEqual(ids(urgency='high'), [overdue.pk])
        self.assertEqual(ids(status='responded'), [waiting.pk])
        self.assertEqual(ids(assigned_to=str(self.hr.pk)), [waiting.pk])
        self.assertEqual(ids(overdue='1'), [overdue.pk])
        self.assertEqual(ids(search=new.reference), [new.pk])
        self.assertEqual(ids(sort='priority')[0], overdue.pk)
        self.assertEqual(ids(assigned_to='9' * 40), [])

    def test_escalation_tells_hr_and_ignores_enquiries_waiting_for_the_employee(self):
        late, waiting = self.submit(), self.submit()
        past = timezone.now() - timedelta(hours=1)
        Enquiry.objects.filter(pk=late.pk).update(due_at=past)
        Enquiry.objects.filter(pk=waiting.pk).update(due_at=past, status='responded')
        self.assertEqual(process_sla_escalations(), 1)
        late.refresh_from_db()
        self.assertEqual((late.status, late.approval_required), ('escalated', False))
        self.assertEqual(self.notified(late), {self.hr.pk, self.hr2.pk})

    # ── Misfiled enquiries ──────────────────────────────────────────────────
    def test_hr_passes_a_misfiled_enquiry_on_without_its_internal_notes(self):
        enquiry = self.submit(subject='Laptop is broken')
        hr, manager = self.api(self.hr), self.api(self.manager)
        hr.post(f'{DESK}{enquiry.pk}/reply/', {'body': 'HR only remark', 'is_internal': True}, format='json')
        Enquiry.objects.filter(pk=enquiry.pk).update(admin_notes='HR file note')
        mail.outbox.clear()
        for payload in ({'team': 'it_request'}, {'team': 'hr', 'reason': 'x'}, {'team': 'talent_requisition', 'reason': 'x'}):
            self.assertEqual(hr.post(f'{DESK}{enquiry.pk}/pass/', payload, format='json').status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            response = hr.post(f'{DESK}{enquiry.pk}/pass/', {'team': 'it_request', 'reason': 'This is a laptop fault'}, format='json')
        self.assertEqual(response.data['department'], 'IT / Digital')
        self.assertEqual(hr.get(f'{DESK}{enquiry.pk}/').status_code, 404)
        seen = manager.get(f'{GENERAL}{enquiry.pk}/')
        self.assertEqual(seen.status_code, 200)
        self.assertIn('This is a laptop fault', str(seen.data))
        self.assertNotIn('HR only remark', str(seen.data))
        self.assertNotIn('HR file note', str(seen.data))
        self.assertEqual(self.api(self.employee).get(f'{GENERAL}mine/{enquiry.pk}/').data['enquiry']['department'], 'IT / Digital')
        self.assertEqual(len(mail.outbox), 1)

    def test_enquiry_manager_sends_a_misfiled_hr_matter_to_hr(self):
        enquiry = self.submit(inquiry_type='general', service='general')
        client = self.api(self.manager)
        self.assertEqual(client.post(f'{GENERAL}{enquiry.pk}/send-to-hr/', {}, format='json').status_code, 400)
        self.assertEqual(client.post(f'{GENERAL}{enquiry.pk}/send-to-hr/', {'reason': 'Salary'}, format='json').status_code, 200)
        self.assertEqual(client.get(f'{GENERAL}{enquiry.pk}/').status_code, 404)
        self.assertEqual(self.api(self.hr).get(f'{DESK}{enquiry.pk}/').status_code, 200)
        self.assertTrue({self.hr.pk, self.hr2.pk} <= self.notified(enquiry))

    def test_external_hr_enquiry_is_answered_by_email(self):
        enquiry = Enquiry.objects.create(name='Visitor', email='visitor@example.test', phone='1', subject='Reference letter',
                                         message='Former employee letter', inquiry_type='hr', service='hr')
        route_enquiry(enquiry)
        self.api(self.hr).post(f'{DESK}{enquiry.pk}/reply/', {'body': 'It is ready.'}, format='json')
        self.assertEqual(mail.outbox[-1].to, ['visitor@example.test'])

    def test_admin_site_filter_hides_hr_enquiries_from_other_staff(self):
        self.submit()
        for user, count in ((self.manager, 0), (self.head, 0), (self.hr, 1), (self.admin, 1)):
            self.assertEqual(visible_enquiries(Enquiry.objects.all(), user).count(), count)
