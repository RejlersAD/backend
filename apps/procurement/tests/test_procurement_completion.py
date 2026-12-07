"""Controlled completion of Procurement cancellation and outcome delivery."""

from copy import deepcopy
from decimal import Decimal
import hashlib
from threading import Event, Thread
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core import mail
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.procurement.models import PurchaseOrder, PurchaseRequisition, Vendor
from apps.procurement.services.requisition_workflow import RequisitionWorkflowService
from apps.procurement.services.requisition_concurrency import StaleRequisition
from apps.procurement.services.receiving import decide_receipt, record_receipt
from apps.procurement.services.requisition_conversion import RequisitionConversionService
from apps.procurement.services.purchase_order_approvals import record_decision
from apps.procurement.services.vendor_transmission import (
    TRANSMISSION_KEY,
    VendorTransmissionConflict,
    VendorTransmissionFailure,
    VendorTransmissionUncertain,
    reconcile_vendor_transmission,
    transmit_purchase_order,
)
from apps.rbac.models import AuditLog
from .approval_fixtures import grant_approval, set_position


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    TEAMS_APPROVAL_WEBHOOK_URL='',
    WEB_PUSH_VAPID_PRIVATE_KEY='',
)
class RequisitionCancellationTests(TestCase):
    def setUp(self):
        self.issuer = get_user_model().objects.create_user(
            'completion-issuer', email='completion-issuer@example.test',
        )
        self.other = get_user_model().objects.create_user(
            'completion-other', email='completion-other@example.test',
        )
        self.pr = PurchaseRequisition.objects.create(
            pr_number='PR-COMPLETION-CANCEL',
            issued_by=self.issuer,
            status='submitted',
            approval_workflow_config=[{
                'level': 0, 'role': 'Procurement Department',
                'user_id': str(self.other.pk), 'user_email': self.other.email,
                'status': 'pending', 'assignment_id': 'completion-assignment',
            }],
        )

    def test_cancel_preserves_reason_assignment_and_audit_and_notifies_participants(self):
        expected = self.pr.updated_at.isoformat()
        with (
            patch('apps.notifications.services.NotificationService.create_notification') as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            cancelled = RequisitionWorkflowService.cancel(
                self.pr.pk, self.issuer, 'The business requirement is no longer active.', expected,
            )

        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, 'cancelled')
        history = cancelled.price_remarks_data['cancellation_history']
        self.assertEqual(history[-1]['reason'], 'The business requirement is no longer active.')
        self.assertEqual(history[-1]['from_status'], 'submitted')
        self.assertTrue(cancelled.approval_workflow_config[0]['assignment_cancelled_at'])
        audit = AuditLog.objects.get(
            resource_type='PurchaseRequisition',
            resource_id=str(cancelled.pk),
            metadata__command='cancel_requisition',
        )
        self.assertEqual(audit.user, self.issuer)
        self.assertEqual(audit.changes['status'], {'before': 'submitted', 'after': 'cancelled'})
        self.assertTrue(notify.called)
        self.assertTrue(all(call.kwargs['metadata']['requires_action'] is False
                            for call in notify.call_args_list))

    def test_cancel_denies_non_issuer_requires_reason_and_rejects_stale_token(self):
        with self.assertRaises(PermissionDenied):
            RequisitionWorkflowService.cancel(
                self.pr.pk, self.other, 'A valid cancellation reason.',
                self.pr.updated_at.isoformat(),
            )
        with self.assertRaisesMessage(ValidationError, 'at least 10'):
            RequisitionWorkflowService.cancel(
                self.pr.pk, self.issuer, 'short', self.pr.updated_at.isoformat(),
            )
        stale = self.pr.updated_at.isoformat()
        PurchaseRequisition.objects.filter(pk=self.pr.pk).update(notes='changed', updated_at=timezone.now())
        self.pr.refresh_from_db()
        with self.assertRaises(StaleRequisition):
            RequisitionWorkflowService.cancel(
                self.pr.pk, self.issuer, 'A valid cancellation reason.', stale,
            )

    def test_cancel_rejects_a_converted_or_linked_requisition(self):
        vendor = Vendor.objects.create(vendor_code='CANCEL-VENDOR', name='Cancellation Vendor')
        PurchaseOrder.objects.create(
            po_number='RAD-PRJ-PUR-9200_2026',
            pr_reference=self.pr,
            vendor=vendor,
            title='Linked order',
            category='other',
            total_amount='100.00',
        )
        with self.assertRaisesMessage(ValidationError, 'purchase order cannot be cancelled'):
            RequisitionWorkflowService.cancel(
                self.pr.pk, self.issuer, 'The project no longer requires this request.',
                self.pr.updated_at.isoformat(),
            )

    def test_final_approval_and_rejection_notify_requester_as_information(self):
        for event in ('approved', 'rejected'):
            with self.subTest(event=event):
                pr = PurchaseRequisition.objects.create(
                    pr_number=f'PR-COMPLETION-{event.upper()}',
                    issued_by=self.issuer,
                    status='submitted',
                    approval_workflow_config=[{
                        'level': 0, 'role': 'Procurement Department',
                        'user_id': str(self.other.pk), 'user_email': self.other.email,
                        'status': 'pending', 'assignment_id': f'completion-{event}',
                    }],
                )
                with (
                    patch(
                        'apps.procurement.services.requisition_workflow.eligible_stage_assignee',
                        return_value=True,
                    ),
                    patch('apps.notifications.services.NotificationService.create_notification') as notify,
                    self.captureOnCommitCallbacks(execute=True),
                ):
                    if event == 'approved':
                        RequisitionWorkflowService.approve(pr.pk, self.other)
                    else:
                        RequisitionWorkflowService.reject(
                            pr.pk, self.other, 'The requirement is no longer acceptable.',
                        )
                event_type = f'pr_{event}'
                self.assertTrue(any(
                    call.kwargs['metadata'].get('event_type') == event_type
                    and call.kwargs['metadata'].get('requires_action') is False
                    for call in notify.call_args_list
                ))


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='procurement@example.test',
    TEAMS_APPROVAL_WEBHOOK_URL='',
    WEB_PUSH_VAPID_PRIVATE_KEY='',
)
class VendorTransmissionTests(TestCase):
    def setUp(self):
        self.actor = get_user_model().objects.create_user(
            'completion-buyer', email='completion-buyer@example.test',
        )
        self.vendor = Vendor.objects.create(
            vendor_code='TRANSMIT-VENDOR',
            name='Authorized Test Vendor',
            email='approved-test-recipient@example.test',
            status='active',
        )
        self.pr = PurchaseRequisition.objects.create(
            pr_number='RAD-PRJ-PR-9201_2026',
            issued_by=self.actor,
            status='approved',
        )
        self.order = PurchaseOrder.objects.create(
            po_number='RAD-PRJ-PUR-9201_2026',
            pr_reference=self.pr,
            vendor=self.vendor,
            seller_email=self.vendor.email,
            title='Controlled transmission test',
            description='<p>Approved test scope</p>',
            category='other',
            payment_terms='30 days',
            items=[{
                'description': 'Test service',
                'quantity': '1',
                'unit': 'LOT',
                'unit_price': '100.00',
                'total': '100.00',
            }],
            total_amount='100.00',
            net_amount='100.00',
            currency='AED',
            created_by=self.actor,
            approval_log=[{
                'stage': 'Final Management Sign-off',
                'level': 0,
                'approver': 'Recorded approved signer',
                'status': 'Approved',
            }],
            contact_persons={},
        )

    def transmit(self, **changes):
        self.order.refresh_from_db()
        payload = {
            'request_id': str(uuid4()),
            'expected_updated_at': self.order.updated_at.isoformat(),
        }
        payload.update(changes)
        with patch(
            'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
            return_value=(b'%PDF synthetic approved order', []),
        ):
            return transmit_purchase_order(self.order, self.actor, payload)

    def test_accepted_transmission_attaches_approved_pdf_and_marks_only_transport_acceptance(self):
        with self.captureOnCommitCallbacks(execute=True):
            order, attempt, replayed = self.transmit()

        self.assertFalse(replayed)
        self.assertEqual(order.status, 'sent')
        self.assertEqual(attempt['status'], 'accepted_by_transport')
        self.assertTrue(attempt['smtp_accepted_at'])
        self.assertFalse(attempt['delivery_confirmed'])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.vendor.email])
        self.assertTrue(mail.outbox[0].attachments[0][0].startswith('RAD-PRJ-PUR-9201_2026_Purchase_Order_'))
        self.assertTrue(AuditLog.objects.filter(
            resource_id=str(order.pk),
            metadata__transmission_status='accepted_by_transport',
        ).exists())

    def test_duplicate_request_replays_without_second_email(self):
        first_request = str(uuid4())
        self.order.refresh_from_db()
        token = self.order.updated_at.isoformat()
        with patch(
            'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
            return_value=(b'%PDF synthetic approved order', []),
        ):
            transmit_purchase_order(self.order, self.actor, {
                'request_id': first_request, 'expected_updated_at': token,
            })
            updated, attempt, replayed = transmit_purchase_order(self.order, self.actor, {
                'request_id': first_request, 'expected_updated_at': token,
            })
        self.assertTrue(replayed)
        self.assertEqual(attempt['status'], 'accepted_by_transport')
        self.assertEqual(updated.status, 'sent')
        self.assertEqual(len(mail.outbox), 1)

    def test_missing_email_stale_revision_and_unapproved_order_are_blocked(self):
        self.order.seller_email = ''
        self.vendor.email = 'invalid'
        self.vendor.save(update_fields=['email'])
        self.order.save(update_fields=['seller_email'])
        with self.assertRaisesMessage(ValidationError, 'valid vendor email'):
            self.transmit()

        self.order.seller_email = self.vendor.email = 'valid@example.test'
        self.vendor.save(update_fields=['email'])
        self.order.save(update_fields=['seller_email'])
        stale = self.order.updated_at.isoformat()
        PurchaseOrder.objects.filter(pk=self.order.pk).update(notes='concurrent change', updated_at=timezone.now())
        self.order.refresh_from_db()
        with self.assertRaises(VendorTransmissionConflict):
            self.transmit(expected_updated_at=stale)

        self.order.approval_log = []
        self.order.save(update_fields=['approval_log'])
        with self.assertRaises(ValidationError):
            self.transmit()

    def test_transport_failure_is_audited_not_sent_and_can_retry_with_new_request(self):
        with (
            patch(
                'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
                return_value=(b'%PDF synthetic approved order', []),
            ),
            patch(
                'apps.procurement.services.vendor_transmission.EmailMultiAlternatives.send',
                side_effect=ConnectionError('test transport unavailable'),
            ),
            patch('apps.notifications.services.NotificationService.create_notification') as notify,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.order.refresh_from_db()
            with self.assertRaises(VendorTransmissionFailure):
                transmit_purchase_order(self.order, self.actor, {
                    'request_id': str(uuid4()),
                    'expected_updated_at': self.order.updated_at.isoformat(),
                })

        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'draft')
        self.assertEqual(self.order.contact_persons[TRANSMISSION_KEY][-1]['status'], 'failed')
        self.assertEqual(len(mail.outbox), 0)
        self.assertTrue(notify.called)
        retry, attempt, replayed = self.transmit()
        self.assertFalse(replayed)
        self.assertEqual(retry.status, 'sent')
        self.assertEqual(attempt['status'], 'accepted_by_transport')

    def test_inactive_actor_cannot_reserve_a_transmission(self):
        self.actor.is_active = False
        self.order.refresh_from_db()
        with self.assertRaises(PermissionDenied):
            transmit_purchase_order(self.order, self.actor, {
                'request_id': str(uuid4()),
                'expected_updated_at': self.order.updated_at.isoformat(),
            })
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'draft')
        self.assertFalse((self.order.contact_persons or {}).get(TRANSMISSION_KEY))

    def test_new_uuid_cannot_duplicate_a_queued_attempt_and_same_uuid_cannot_resume_it(self):
        self.order.refresh_from_db()
        first = {
            'request_id': str(uuid4()),
            'expected_updated_at': self.order.updated_at.isoformat(),
        }
        with patch(
            'apps.procurement.services.vendor_transmission.EmailMultiAlternatives.send',
            side_effect=RuntimeError('interrupt before transport completion'),
        ):
            with self.assertRaises(VendorTransmissionFailure):
                transmit_purchase_order(self.order, self.actor, first)

        self.order.refresh_from_db()
        contacts = self.order.contact_persons
        attempts = contacts[TRANSMISSION_KEY]
        attempts[-1]['status'] = 'queued'
        attempts[-1].pop('failed_at', None)
        self.order.contact_persons = contacts
        self.order.save(update_fields=['contact_persons', 'updated_at'])

        with self.assertRaisesMessage(VendorTransmissionConflict, 'queued or its outcome is uncertain'):
            transmit_purchase_order(self.order, self.actor, {
                **first, 'expected_updated_at': self.order.updated_at.isoformat(),
            })
        with self.assertRaisesMessage(VendorTransmissionConflict, 'Another transmission'):
            transmit_purchase_order(self.order, self.actor, {
                'request_id': str(uuid4()),
                'expected_updated_at': self.order.updated_at.isoformat(),
            })

    def test_accepted_smtp_followed_by_persistence_failure_remains_uncertain_without_resend(self):
        self.order.refresh_from_db()
        payload = {
            'request_id': str(uuid4()),
            'expected_updated_at': self.order.updated_at.isoformat(),
        }
        with (
            patch(
                'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
                return_value=(b'%PDF synthetic approved order', []),
            ),
            patch(
                'apps.procurement.services.vendor_transmission.EmailMultiAlternatives.send',
                return_value=1,
            ) as send,
            patch(
                'apps.procurement.services.vendor_transmission._finish_transmission',
                side_effect=RuntimeError('database unavailable after SMTP acceptance'),
            ),
        ):
            with self.assertRaises(VendorTransmissionUncertain):
                transmit_purchase_order(self.order, self.actor, payload)
        self.assertEqual(send.call_count, 1)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'draft')
        self.assertEqual(self.order.contact_persons[TRANSMISSION_KEY][-1]['status'], 'queued')
        with self.assertRaises(VendorTransmissionConflict):
            transmit_purchase_order(self.order, self.actor, payload)
        self.assertEqual(send.call_count, 1)

    def test_stale_queued_attempt_requires_explicit_reconciliation_and_does_not_resend(self):
        self.order.refresh_from_db()
        request_id = str(uuid4())
        self.order.contact_persons = {TRANSMISSION_KEY: [{
            'request_id': request_id,
            'status': 'queued',
            'actor_id': str(self.actor.pk),
            'content_fingerprint': 'po-v1:historical',
            'queued_at': '2026-12-01T08:00:00+00:00',
        }]}
        self.order.save(update_fields=['contact_persons', 'updated_at'])
        with patch(
            'apps.procurement.services.vendor_transmission.EmailMultiAlternatives.send',
        ) as send:
            reconciled, attempt = reconcile_vendor_transmission(self.order, self.actor, {
                'request_id': request_id,
                'expected_updated_at': self.order.updated_at.isoformat(),
                'outcome': 'delivery_uncertain',
                'reason': 'SMTP acceptance was not persisted before process interruption.',
            })
        self.assertEqual(attempt['status'], 'delivery_uncertain')
        self.assertEqual(reconciled.status, 'draft')
        send.assert_not_called()

    def test_transmission_evidence_includes_pdf_digest_and_survives_ordinary_updates(self):
        with patch(
            'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
            return_value=(b'%PDF exact-approved-bytes', []),
        ):
            order, attempt, _replayed = transmit_purchase_order(
                self.order, self.actor, {
                    'request_id': str(uuid4()),
                    'expected_updated_at': self.order.updated_at.isoformat(),
                },
            )
        self.assertEqual(attempt['attachment_sha256'], hashlib.sha256(b'%PDF exact-approved-bytes').hexdigest())
        self.assertEqual(attempt['attachment_size'], len(b'%PDF exact-approved-bytes'))
        order.refresh_from_db()
        original = deepcopy(order.contact_persons[TRANSMISSION_KEY])
        from apps.procurement.serializers import PurchaseOrderSerializer
        serializer = PurchaseOrderSerializer(
            order,
            data={
                'contact_persons': {'_vendor_transmission_history': []},
                'notes': 'Ordinary internal note',
            },
            partial=True,
            context={'request': SimpleNamespace(user=self.actor)},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        serializer.save()
        order.refresh_from_db()
        self.assertEqual(order.contact_persons[TRANSMISSION_KEY], original)


@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='procurement@example.test',
    TEAMS_APPROVAL_WEBHOOK_URL='',
    WEB_PUSH_VAPID_PRIVATE_KEY='',
)
class ProcurementEndToEndCompletionTests(TestCase):
    def test_pr_approval_po_transmission_partial_and_full_receipt_complete(self):
        issuer = get_user_model().objects.create_user(
            'completion-chain-issuer', email='completion-chain-issuer@example.test',
        )
        approver = get_user_model().objects.create_user(
            'completion-chain-approver', email='completion-chain-approver@example.test',
        )
        ceo = get_user_model().objects.create_user(
            'completion-chain-ceo',
            email='completion-chain-ceo@example.test',
            first_name='Jarmo',
            last_name='Suominen',
        )
        grant_approval(approver, 'procurement_requisitions')
        grant_approval(ceo, 'procurement_orders')
        set_position(approver, 'Engineer')
        set_position(ceo, 'CEO')
        for user in (approver, ceo):
            profile = user.rbac_profile
            profile.signature_image = f'signature-{user.pk}'
            profile.save(update_fields=['signature_image'])
        vendor = Vendor.objects.create(
            vendor_code='COMPLETION-CHAIN',
            name='Completion Chain Vendor',
            email='authorized-chain-recipient@example.test',
            status='active',
        )
        pr = PurchaseRequisition.objects.create(
            pr_number='RAD-PRJ-PR-9300_2026',
            issued_by=issuer,
            requested_by=issuer,
            vendor=vendor,
            requisition_type='general',
            po_applicable=True,
            product_service='End-to-end procurement service',
            items=[{
                'description': 'Test service', 'quantity': '1',
                'unit': 'LOT', 'unit_price': '100.00', 'total': '100.00',
            }],
            total_price=Decimal('100.00'),
            currency='AED',
            approval_workflow_config=[{
                'level': 1, 'role': 'Level 1 Approver', 'stage': 'Level 1 - Approver 1',
                'user_id': str(approver.pk), 'user_email': approver.email,
                'status': 'pending', 'assignment_id': 'chain-level-one',
            }],
        )
        request = SimpleNamespace(user=issuer, data={})

        with (
            patch('apps.notifications.services.NotificationService.create_notification'),
            patch(
                'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
                return_value=(b'%PDF synthetic approved order', []),
            ),
            patch('apps.procurement.services.receiving._require_access'),
            patch('apps.procurement.services.receiving.request_action_allowed', return_value=True),
            patch('apps.rbac.approval_eligibility.require_configured_approval'),
            self.captureOnCommitCallbacks(execute=True),
        ):
            submitted = RequisitionWorkflowService.submit(pr.pk, issuer)
            self.assertEqual(submitted.status, 'submitted')
            approved = RequisitionWorkflowService.approve(
                pr.pk, get_user_model().objects.get(pk=approver.pk), require_signature=True,
            )
            self.assertEqual(approved.status, 'approved')
            converted, order = RequisitionConversionService.convert(pr.pk, issuer)
            self.assertEqual(converted.status, 'converted')
            order, _entry = record_decision(order, ceo, 'approve', require_signature=True)
            self.assertIsNotNone(order.approved_at)
            order, transmission, replayed = transmit_purchase_order(order, issuer, {
                'request_id': str(uuid4()),
                'expected_updated_at': order.updated_at.isoformat(),
            })
            self.assertFalse(replayed)
            self.assertEqual(transmission['status'], 'accepted_by_transport')
            self.assertEqual(order.status, 'sent')

            def receipt_payload(receiving_order, quantity):
                return {
                    'purchase_order': receiving_order,
                    'operation_key': uuid4(),
                    'expected_po_updated_at': receiving_order.updated_at.isoformat(),
                    'items_received': [{
                        'line_id': 'line:1', 'received_qty': quantity, 'rejected_qty': '0',
                    }],
                }

            first = record_receipt(receipt_payload(order, '0.50'), request)
            request.data = {'expected_updated_at': first.updated_at.isoformat()}
            first = decide_receipt(first, request, accept=True)
            self.assertEqual(first.status, 'accepted')
            order.refresh_from_db()
            second = record_receipt(receipt_payload(order, '0.50'), request)
            request.data = {'expected_updated_at': second.updated_at.isoformat()}
            second = decide_receipt(second, request, accept=True)
            self.assertEqual(second.status, 'accepted')
            order.refresh_from_db()

            from apps.procurement.serializers import PurchaseOrderSerializer

            serializer = PurchaseOrderSerializer(
                order,
                data={'status': 'completed'},
                partial=True,
                context={'request': request},
            )
            self.assertTrue(serializer.is_valid(), serializer.errors)
            completed = serializer.save()

        self.assertEqual(completed.status, 'completed')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [vendor.email])


@skipUnless(connection.vendor == 'postgresql', 'Concurrent transmission requires isolated PostgreSQL row locks.')
@override_settings(
    EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
    DEFAULT_FROM_EMAIL='procurement@example.test',
)
class VendorTransmissionConcurrencyTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.actor = get_user_model().objects.create_user(
            'completion-transmission-race',
            email='completion-transmission-race@example.test',
        )
        vendor = Vendor.objects.create(
            vendor_code='TRANSMISSION-RACE',
            name='Transmission Race Vendor',
            email='authorized-race-recipient@example.test',
            status='active',
        )
        pr = PurchaseRequisition.objects.create(
            pr_number='RAD-PRJ-PR-9400_2026',
            issued_by=self.actor,
            vendor=vendor,
            status='approved',
        )
        self.order = PurchaseOrder.objects.create(
            po_number='RAD-PRJ-PUR-9400_2026',
            pr_reference=pr,
            vendor=vendor,
            seller_email=vendor.email,
            title='Concurrent transmission test',
            category='other',
            total_amount='100.00',
            created_by=self.actor,
            approval_log=[{
                'stage': 'Historical approved signer',
                'status': 'Approved',
                'approver': 'Recorded Signer',
            }],
        )

    def test_different_uuid_requests_cannot_send_two_vendor_copies(self):
        started = Event()
        release = Event()
        results = {}
        token = self.order.updated_at.isoformat()

        sent_subjects = []

        def accepted(message, *args, **kwargs):
            sent_subjects.append(message.subject)
            started.set()
            if not release.wait(10):
                raise RuntimeError('Test release timed out')
            return 1

        def transmit(name, request_id):
            close_old_connections()
            actor = get_user_model().objects.get(pk=self.actor.pk)
            try:
                results[name] = transmit_purchase_order(self.order, actor, {
                    'request_id': request_id,
                    'expected_updated_at': token,
                })
            except Exception as exc:
                results[name] = exc
            finally:
                close_old_connections()

        first_id, second_id = str(uuid4()), str(uuid4())
        with (
            patch(
                'apps.procurement.services.vendor_transmission.build_purchase_order_pdf',
                return_value=(b'%PDF concurrent approved bytes', []),
            ),
            patch(
                'apps.procurement.services.vendor_transmission.EmailMultiAlternatives.send',
                side_effect=accepted,
                autospec=True,
            ) as send,
        ):
            first = Thread(target=transmit, args=('first', first_id))
            first.start()
            self.assertTrue(started.wait(10))
            second = Thread(target=transmit, args=('second', second_id))
            second.start()
            second.join(10)
            self.assertFalse(second.is_alive())
            release.set()
            first.join(10)
            self.assertFalse(first.is_alive())

        self.assertIsInstance(results['second'], VendorTransmissionConflict)
        self.assertEqual(sent_subjects, [f'Purchase Order {self.order.po_number}'])
        self.assertEqual(send.call_count, 1)
        self.assertNotIsInstance(results['first'], Exception)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'sent')
        attempts = self.order.contact_persons[TRANSMISSION_KEY]
        self.assertEqual(len(attempts), 1)
        self.assertEqual(attempts[0]['status'], 'accepted_by_transport')
