"""Rejected orders can be corrected and sent again; stale or blocked decisions cannot."""

from django.test import TestCase, override_settings

from apps.notifications.models import Notification
from apps.procurement.models import PurchaseOrder, Vendor
from apps.procurement.services.purchase_order_approvals import pending_entries_for, record_decision
from apps.procurement.services.purchase_order_content import APPROVAL_ROUNDS
from apps.procurement.tests.approval_fixtures import set_position
from apps.procurement.tests import test_po_approved_content as content


@override_settings(
    ROOT_URLCONF='apps.procurement.tests.test_po_approved_content',
    TEAMS_APPROVAL_WEBHOOK_URL='', WEB_PUSH_VAPID_PRIVATE_KEY='',
)
class PurchaseOrderRevisionTests(TestCase):
    setUp = content.PurchaseOrderApprovedContentTests.setUp
    stage = staticmethod(content.PurchaseOrderApprovedContentTests.stage)
    approve = content.PurchaseOrderApprovedContentTests.approve

    def queue(self, actor=None):
        return len(pending_entries_for(actor or self.signer, PurchaseOrder.objects.filter(pk=self.order.pk)))

    def reject(self, actor=None):
        self.order, _ = record_decision(
            self.order, actor or self.signer, 'reject', comment='Price is too high',
            **({'expected_updated_at': self.order.updated_at} if self.order.contact_persons.get(APPROVAL_ROUNDS) else {}),
        )

    def token(self):
        self.order.refresh_from_db()
        return self.order.updated_at.isoformat()

    def send(self, command, token=None):
        return self.client.post(f'{self.url}{command}/', {'expected_updated_at': token or self.token()}, format='json')

    def test_rejected_order_is_corrected_and_approved_in_a_new_round(self):
        self.order.approval_log.append(self.stage(self.next_signer, 1))
        self.order.save()
        self.approve()
        self.reject(self.next_signer)
        self.assertTrue(self.client.get(self.url).data['can_reopen'])
        response = self.send('reopen')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['revision_in_progress'])
        self.assertFalse(response.data['commercial_edit_locked'])
        self.assertNotIn(APPROVAL_ROUNDS, response.data['contact_persons'])
        self.assertEqual(response.data['approval_rounds'][0]['rejection_reason'], 'Price is too high')
        self.assertEqual([row['status'] for row in response.data['approval_log']], ['Pending', 'Pending'])
        self.assertFalse(any(row.get('signature') for row in response.data['approval_log']))
        self.assertEqual(self.queue(), 0)
        Notification.objects.all().delete()

        # Saving the correction, including contacts echoed by the form, sends nothing.
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(self.url, {
                'entered_amount': '80', 'vat_basis': 'none', 'contact_persons': {'purchase_summary': 'Lower price'},
            }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['revision_in_progress'])
        self.assertEqual(self.queue(), 0)
        self.assertFalse(Notification.objects.exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = self.send('submit')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['revision_in_progress'])
        self.assertEqual(self.queue(), 1)
        self.assertEqual(Notification.objects.filter(recipient=self.signer, metadata__requires_action=True).count(), 1)
        self.order.refresh_from_db()
        archived = self.order.contact_persons[APPROVAL_ROUNDS][0]
        self.assertEqual([row['status'] for row in archived['approval_log']], ['Approved', 'Rejected'])
        self.assertTrue(archived['approval_log'][0]['signature'])
        self.assertEqual(archived['snapshot']['net_amount'], '100.00')

        for actor in (self.signer, self.next_signer):
            self.order, _ = record_decision(
                self.order, actor, 'approve', require_signature=True, expected_updated_at=self.order.updated_at,
            )
        detail = self.client.get(self.url).data
        self.assertTrue(detail['can_send_to_vendor'], detail['lifecycle_block_reason'])

    def test_approver_can_be_replaced_while_reopened(self):
        self.reject()
        self.assertEqual(self.send('reopen').status_code, 200)
        response = self.client.patch(self.url, {'approval_log': [self.stage(self.next_signer)]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.send('submit').status_code, 200)
        self.assertEqual((self.queue(), self.queue(self.next_signer)), (0, 1))

    def test_second_rejection_can_be_reopened_again(self):
        for expected in (1, 2):
            self.reject()
            self.assertEqual(self.send('reopen').status_code, 200)
            self.assertEqual(self.send('submit').status_code, 200)
            self.order.refresh_from_db()
            self.assertEqual(len(self.order.contact_persons[APPROVAL_ROUNDS]), expected)

    def test_reopen_and_submit_are_refused_in_the_wrong_state(self):
        self.assertEqual(self.send('reopen').status_code, 400)
        self.assertEqual(self.send('submit').status_code, 400)
        old = self.token()
        self.reject()
        self.assertEqual(self.send('reopen', old).status_code, 409)
        self.assertEqual(self.client.post(f'{self.url}reopen/', {}, format='json').status_code, 400)
        self.client.force_authenticate(self.signer)
        self.assertEqual(self.send('reopen').status_code, 403)
        self.client.force_authenticate(self.editor)
        self.assertEqual(self.send('reopen').status_code, 200)
        self.assertEqual(self.send('reopen').status_code, 400)

    def test_submit_names_an_approver_who_cannot_approve(self):
        self.reject()
        self.send('reopen')
        set_position(self.signer, 'Unlisted title')
        response = self.send('submit')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('HR job title', str(response.data))

    def test_decision_on_a_changed_order_is_refused(self):
        opened = self.token()
        self.client.patch(self.url, {'entered_amount': '900', 'vat_basis': 'none'}, format='json')
        self.client.force_authenticate(self.signer)
        for decision in ('approve', 'reject'):
            response = self.client.post(
                f'{self.url}{decision}/', {'note': 'Reviewed order', 'expected_updated_at': opened}, format='json')
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data['code'], 'stale_purchase_order')
        self.order.refresh_from_db()
        self.assertEqual(self.order.approval_log[0]['status'], 'Pending')
        response = self.client.post(f'{self.url}approve/', {'expected_updated_at': self.token()}, format='json')
        self.assertEqual(response.status_code, 200, response.data)

    def test_blocked_vendor_cannot_be_selected_approved_or_sent(self):
        for state in ('blacklisted', 'inactive'):
            blocked = Vendor.objects.create(vendor_code=state, name=f'{state} supplier', status=state)
            response = self.client.patch(self.url, {'vendor': str(blocked.pk)}, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn(state, str(response.data['vendor']))
            response = self.client.post(content.BASE, {
                'po_number': 'RAD-GEN-PUR-0092_2026', 'vendor': str(blocked.pk), 'pr_reference': str(self.pr.pk),
                'title': 'New order', 'category': 'other', 'total_amount': '10', 'currency': 'AED',
            }, format='json')
            self.assertEqual(response.status_code, 400, response.data)
            self.assertIn('vendor', response.data)
        Vendor.objects.filter(pk=self.vendor.pk).update(status='blacklisted')
        self.assertEqual(self.client.patch(self.url, {'notes': 'Still editable'}, format='json').status_code, 200)
        self.client.force_authenticate(self.signer)
        response = self.client.post(f'{self.url}approve/', {'expected_updated_at': self.token()}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn('blacklisted', str(response.data['error']))
        Vendor.objects.filter(pk=self.vendor.pk).update(status='active')
        self.order.refresh_from_db()
        self.approve()
        Vendor.objects.filter(pk=self.vendor.pk).update(status='blacklisted')
        self.client.force_authenticate(self.editor)
        detail = self.client.get(self.url).data
        self.assertFalse(detail['can_send_to_vendor'])
        self.assertIn('blacklisted', detail['lifecycle_block_reason'])
