"""Filing linked emails and attachments into opportunity folders (synthetic data, private storage)."""
from email.message import EmailMessage
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from apps.sales.email_archive_source import payload_from_eml
from apps.sales.email_filing import EVENT, file_intake, file_mailbox_message
from apps.sales.email_opportunity_matching import Candidate, link_intake
from apps.sales.evidence.attachment_store import ingest_original_eml_attachments
from apps.sales.models import (
    Deal, OpportunityAuditEvent, OpportunityWorkspaceUpload, SalesEmailIntake, SalesMailboxConnection,
)
from apps.sales.tests.test_opportunity_workspace import CONFIG
from apps.sales.tests.test_private_attachments import PrivateFixtures

MAILBOX = 'sales@example.test'
AWARD_TEXT = b'Letter of Award\nWe are pleased to award the engineering services.\n'


def original_email(*, subject='RADAI-TEST RFQ SOURCE-123', message_id='<source-123@example.test>',
                   rfq=b'%PDF-synthetic', extra=()):
    message = EmailMessage()
    message['Subject'] = subject
    message['From'] = 'Buyer Name <buyer@example.test>'
    message['To'] = MAILBOX
    message['Message-ID'] = message_id
    message['Received'] = 'by delivery.example.test; Tue, 03 Nov 2026 09:00:00 +0000'
    message.set_content('Client Company: Synthetic Client\nRFQ Reference: SOURCE-123\nPlease quote.')
    message.add_attachment(rfq, maintype='application', subtype='pdf', filename='RFQ.pdf')
    for name, content in extra:
        message.add_attachment(content, maintype='text', subtype='plain', filename=name)
    return message.as_bytes()


@override_settings(**CONFIG)
class EmailFilingTests(PrivateFixtures, TestCase):
    def archive_intake(self, raw):
        intake = SalesEmailIntake.objects.create(**payload_from_eml(raw, MAILBOX))
        ingest_original_eml_attachments(intake, MAILBOX, raw)
        return intake

    def link(self, intake, *, actor=None, method='reviewed_match'):
        with self.captureOnCommitCallbacks(execute=True):
            link_intake(intake, Candidate(deal=self.opportunity, signals=['same_reference']),
                        actor=actor if actor is not None else self.actor, method=method)

    def uploads(self, **filters):
        return OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.opportunity, status='ready',
                                                         **filters)

    def filing(self):
        return OpportunityAuditEvent.objects.filter(opportunity=self.opportunity, event_type=EVENT).latest('occurred_at')

    def test_email_and_attachments_go_to_their_folders_with_traceability(self):
        intake = self.archive_intake(original_email(extra=[('Notice.txt', AWARD_TEXT)]))
        self.link(intake)
        self.assertEqual(sorted(self.uploads().values_list('folder_key', 'name')), sorted([
            ('award', 'Notice.txt'), ('tender', 'RFQ.pdf'),
            ('correspondence', self.uploads(folder_key='correspondence').get().name),
        ]))
        email = self.uploads(folder_key='correspondence').get()
        self.assertTrue(email.name.startswith('Email ') and email.name.endswith('.eml'))
        event = self.filing()
        self.assertEqual(event.actor, self.actor)
        self.assertEqual(event.data['state'], 'complete')
        self.assertEqual(event.data['source_email_intake_id'], str(intake.pk))
        self.assertEqual(event.data['sender_email'], 'buyer@example.test')
        self.assertTrue(event.data['received_at'])
        rfq = next(row for row in event.data['files'] if row['name'] == 'RFQ.pdf')
        self.assertEqual((rfq['status'], rfq['document_type']), ('filed', 'needs_review'))

    def test_refiling_and_duplicate_attachments_store_nothing_new(self):
        intake = self.archive_intake(original_email())
        self.link(intake)
        before = self.uploads().count()
        file_intake(intake.pk, actor_id=self.actor.pk, method='retry')
        self.assertEqual(self.uploads().count(), before)
        self.assertEqual({row['status'] for row in self.filing().data['files']}, {'already_filed'})
        # Another email carrying the same RFQ bytes: only the new email copy is stored.
        second = self.archive_intake(original_email(subject='RADAI-TEST RE: RFQ SOURCE-123',
                                                    message_id='<source-124@example.test>'))
        self.link(second)
        self.assertEqual(self.uploads(name='RFQ.pdf').count(), 1)
        self.assertEqual(self.uploads(folder_key='correspondence').count(), 2)

    def test_same_name_with_new_content_becomes_a_revision_and_keeps_the_original(self):
        self.link(self.archive_intake(original_email()))
        self.link(self.archive_intake(original_email(subject='RADAI-TEST RFQ SOURCE-123 Rev 1',
                                                     message_id='<source-125@example.test>', rfq=b'%PDF-rev1')))
        versions = self.uploads(name='RFQ.pdf').order_by('version_number')
        self.assertEqual([(row.folder_key, row.version_number) for row in versions], [('tender', 1), ('tender', 2)])
        self.assertEqual(versions[0].document_id, versions[1].document_id)
        self.assertEqual(next(row for row in self.filing().data['files'] if row['name'] == 'RFQ.pdf')['status'],
                         'revision')

    def test_automatic_link_files_as_the_owner(self):
        intake = self.archive_intake(original_email())
        with self.captureOnCommitCallbacks(execute=True):
            link_intake(intake, Candidate(deal=self.opportunity, signals=['same_thread']),
                        actor=None, method='automatic')
        self.assertEqual(set(self.uploads().values_list('actor_id', flat=True)), {self.actor.pk})
        event = self.filing()
        self.assertIsNone(event.actor)
        self.assertEqual((event.data['method'], event.data['filed_as_user_id']), ('automatic', self.actor.pk))

    def test_without_an_authorized_user_nothing_is_filed(self):
        stranger = get_user_model().objects.create_user(username='no-access', email='no-access@example.test')
        Deal.objects.filter(pk=self.opportunity.pk).update(owner=stranger)
        self.opportunity.refresh_from_db()
        intake = self.archive_intake(original_email())
        with self.captureOnCommitCallbacks(execute=True):
            link_intake(intake, Candidate(deal=self.opportunity, signals=['same_thread']),
                        actor=None, method='automatic')
        self.assertFalse(self.uploads().exists())
        self.assertEqual(self.filing().data['state'], 'waiting_for_person')
        intake.refresh_from_db()
        self.assertEqual((intake.status, intake.opportunity_id), ('converted', self.opportunity.pk))

    def test_other_opportunities_are_untouched(self):
        other = Deal.objects.create(deal_code='Q-102102', deal_name='Unrelated', client=self.client_record,
                                    owner=self.actor)
        self.link(self.archive_intake(original_email()))
        self.assertFalse(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=other).exists())
        self.assertFalse(OpportunityAuditEvent.objects.filter(opportunity=other, event_type=EVENT).exists())


@override_settings(**CONFIG)
class MailboxFilingTests(PrivateFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.connection = SalesMailboxConnection.objects.create(
            name='Synthetic shared mailbox', tenant_id='synthetic-tenant', client_id='synthetic-client',
            mailbox_address=MAILBOX, auth_mode='application', enabled=False, created_by=self.actor,
        )
        self.raw = original_email(extra=[('Notice.txt', AWARD_TEXT)])

    def mime(self, raw=None):
        return patch('apps.sales.microsoft_graph.SalesMicrosoftGraphService.get_message_mime',
                     return_value=self.raw if raw is None else raw)

    def captured(self, message_id='<source-123@example.test>'):
        return SalesEmailIntake.objects.create(
            source_message_id='graph-message-1', mailbox_connection=self.connection, source_mailbox_address=MAILBOX,
            source_tenant_id='synthetic-tenant', subject='RADAI-TEST RFQ SOURCE-123', sender_email='buyer@example.test',
            received_at='2026-11-03T09:00:00Z', internet_message_id=message_id, body_preview='Please quote.',
            opportunity=self.opportunity, status='converted',
        )

    def test_shared_mailbox_email_is_filed_from_the_original_download(self):
        intake = self.captured()
        with self.mime():
            file_intake(intake.pk, actor_id=self.actor.pk, method='reviewed_match')
        email = OpportunityWorkspaceUpload.objects.get(workspace__opportunity=self.opportunity,
                                                       folder_key='correspondence')
        self.assertEqual(email.size, len(self.raw))
        self.assertEqual(intake.source_attachments.count(), 2)
        self.assertTrue(OpportunityWorkspaceUpload.objects.filter(
            workspace__opportunity=self.opportunity, folder_key='award', name='Notice.txt').exists())

    def test_download_that_does_not_match_the_saved_email_is_not_filed(self):
        intake = self.captured(message_id='<another@example.test>')
        with self.mime():
            self.assertIsNone(file_intake(intake.pk, actor_id=self.actor.pk, method='reviewed_match'))
        self.assertFalse(OpportunityWorkspaceUpload.objects.filter(workspace__opportunity=self.opportunity).exists())
        event = OpportunityAuditEvent.objects.get(opportunity=self.opportunity, event_type=EVENT)
        self.assertEqual(event.data['state'], 'failed')

    def test_live_mailbox_message_used_to_create_an_opportunity_is_filed(self):
        with self.mime():
            results = file_mailbox_message(self.connection.pk, 'graph-message-9', self.opportunity.pk,
                                           actor_id=self.actor.pk, trace={'sender_email': 'buyer@example.test',
                                                                          'received_at': '2026-11-03T09:00:00Z'})
        self.assertEqual(sorted((row['folder'], row['status']) for row in results),
                         [('award', 'filed'), ('correspondence', 'filed'), ('tender', 'filed')])
        event = OpportunityAuditEvent.objects.get(opportunity=self.opportunity, event_type=EVENT)
        self.assertEqual((event.data['source_message_id'], event.data['method']), ('graph-message-9', 'created_from_email'))
