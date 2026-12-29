"""Email-to-opportunity matching before any new VF (synthetic data only)."""

from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.sales.email_opportunity_matching import (
    EmailFacts, auto_link_intake, facts_from_intake, match_email,
)
from apps.sales.evidence_models import SalesEmailIntakeAttachment
from apps.sales.models import Client, Contact, Deal, OpportunityAuditEvent, OpportunityNumberSequence, SalesEmailIntake

from . import test_mailbox_opportunities as mailbox

SCOPE = ' '.join(f'scope item {index} requires detailed engineering of the gas compression train' for index in range(30))


class MatchingFixture(TestCase):
    setUp_mailbox = mailbox.MailboxOpportunityAPITests.setUp
    review = mailbox.MailboxOpportunityAPITests.review
    payload = mailbox.MailboxOpportunityAPITests.payload
    post = mailbox.MailboxOpportunityAPITests.post

    def setUp(self):
        self.setUp_mailbox()
        OpportunityNumberSequence.objects.get_or_create(pk=1)
        self.deal = self.make_deal('Q-102150', 'Gas compression FEED', reference='RFT-2026-001')

    def make_deal(self, code, name, *, client=None, reference='', stage='lead'):
        return Deal.objects.create(deal_code=code, deal_name=name, client=client or self.account,
                                   owner=self.user, client_reference=reference, stage=stage)

    def make_intake(self, key, *, deal=None, conversation='', connection=True, **extra):
        values = {
            'source_message_id': f'synthetic-{key}', 'subject': extra.pop('subject', 'Synthetic email'),
            'sender_email': extra.pop('sender_email', 'buyer@example.test'), 'received_at': timezone.now(),
            'body_preview': extra.pop('body_preview', 'Synthetic body'), 'conversation_id': conversation,
        }
        if connection:
            values.update(mailbox_connection=self.connection, source_mailbox_address=self.connection.mailbox_address,
                          source_tenant_id=self.connection.tenant_id)
        if deal is not None:
            values.update(opportunity=deal, status='converted')
        return SalesEmailIntake.objects.create(**values, **extra)

    def attach(self, intake, *, sha='a' * 64, name='Scope.pdf', size=50_000, text=''):
        return SalesEmailIntakeAttachment.objects.create(
            intake=intake, source_part_index=intake.source_attachments.count(), name=name, size=size,
            sha256=sha, storage_name=f'synthetic/{intake.pk}/{name}', storage_fingerprint='f' * 64,
            text_chunks=[{'location': 'Page 1', 'text': text}] if text else [],
        )


class MatcherTests(MatchingFixture):
    def kinds(self, facts):
        result = match_email(facts)
        return result['state'], {c.deal.deal_code: (c.certainty, c.signals) for c in result['matches']}

    def test_same_thread_is_certain(self):
        self.make_intake('first', deal=self.deal, conversation='conv-1')
        state, found = self.kinds(EmailFacts(conversation_id='conv-1', mailbox_connection_id=self.connection.pk))
        self.assertEqual(state, 'certain')
        self.assertEqual(found['Q-102150'], ('certain', ['same_thread']))

    def test_reference_rules(self):
        lost = self.make_deal('Q-102151', 'Old tender', reference='rft 777', stage='lost')
        self.assertEqual(self.kinds(EmailFacts(client_id=self.account.pk, reference='rft-2026/001'))[0], 'certain')
        state, found = self.kinds(EmailFacts(client_id=self.account.pk, reference='RFT-777'))
        self.assertEqual((state, found[lost.deal_code][1]), ('possible', ['closed_reference']))
        state, found = self.kinds(EmailFacts(reference='RFT-2026-001'))
        self.assertEqual((state, found['Q-102150'][1]), ('possible', ['reference_only']))

    def test_known_different_portal_is_only_possible(self):
        Deal.objects.filter(pk=self.deal.pk).update(
            custom_fields={'email_tender_identity': {'tender_reference': 'RFT-2026-001', 'source_portal': 'Portal A'}})
        state, found = self.kinds(EmailFacts(client_id=self.account.pk, reference='RFT-2026-001',
                                             source_portal='Portal B'))
        self.assertEqual((state, found['Q-102150'][1]), ('possible', ['other_portal_reference']))
        same = EmailFacts(client_id=self.account.pk, reference='RFT-2026-001', source_portal=' portal a ')
        self.assertEqual(self.kinds(same)[0], 'certain')

    def test_identical_document_is_certain_but_logos_are_ignored(self):
        self.attach(self.make_intake('filed', deal=self.deal), sha='b' * 64)
        self.attach(self.make_intake('logo', deal=self.deal), sha='c' * 64, name='image001.png', size=80_000)
        incoming = self.make_intake('new')
        self.attach(incoming, sha='b' * 64)
        self.attach(incoming, sha='c' * 64, name='image001.png', size=80_000)
        result = match_email(facts_from_intake(incoming, {}, client_id=self.account.pk))
        self.assertEqual(result['state'], 'certain')
        self.assertEqual(result['matches'][0].signals, ['same_document'])
        # A document alone never proves the client.
        self.assertEqual(match_email(facts_from_intake(incoming, {}, client_id=None))['state'], 'possible')
        logo_only = self.make_intake('logo-only')
        self.attach(logo_only, sha='c' * 64, name='image001.png', size=80_000)
        self.assertEqual(match_email(facts_from_intake(logo_only, {}, client_id=self.account.pk))['state'], 'none')

    def test_unsafe_strong_signals_are_only_possible(self):
        other_client = Client.objects.create(company_name='Second synthetic client')
        incoming = self.make_intake('incoming')
        self.attach(self.make_intake('filed', deal=self.deal), sha='b' * 64)
        self.attach(incoming, sha='b' * 64)
        with self.subTest('same document, another client'):
            result = match_email(facts_from_intake(incoming, {}, client_id=other_client.pk))
            self.assertEqual((result['state'], result['matches'][0].signals), ('possible', ['same_document']))
        with self.subTest('same document linked to two opportunities'):
            second = self.make_deal('Q-102160', 'Second package')
            self.attach(self.make_intake('filed-2', deal=second), sha='b' * 64)
            self.assertEqual(match_email(facts_from_intake(incoming, {}, client_id=self.account.pk))['state'],
                             'possible')
        with self.subTest('known client differs from the thread opportunity'):
            self.make_intake('thread', deal=self.deal, conversation='conv-9')
            facts = EmailFacts(client_id=other_client.pk, conversation_id='conv-9',
                               mailbox_connection_id=self.connection.pk)
            self.assertEqual(match_email(facts)['state'], 'possible')

    def test_closed_stages_are_never_certain(self):
        for stage in ('awarded', 'converted', 'cancelled'):
            with self.subTest(stage=stage):
                Deal.objects.filter(pk=self.deal.pk).update(stage=stage)
                state, found = self.kinds(EmailFacts(client_id=self.account.pk, reference='RFT-2026-001'))
                self.assertEqual((state, found['Q-102150'][1]), ('possible', ['closed_reference']))

    def test_conflicting_strong_evidence_asks_the_user(self):
        other = self.make_deal('Q-102161', 'Other tender', reference='RFT-2026-555')
        self.make_intake('thread', deal=self.deal, conversation='conv-2')
        facts = EmailFacts(client_id=self.account.pk, reference='RFT-2026-555', conversation_id='conv-2',
                           mailbox_connection_id=self.connection.pk)
        state, found = self.kinds(facts)
        self.assertEqual(state, 'possible')
        self.assertEqual((found['Q-102150'][1], found[other.deal_code][1]), (['same_thread'], ['same_reference']))
        with self.subTest('re-tender: the open and the lost tender share a reference'):
            self.make_deal('Q-102162', 'Lost first round', reference='RFT-2026-001', stage='lost')
            self.assertEqual(self.kinds(EmailFacts(client_id=self.account.pk, reference='RFT-2026-001'))[0],
                             'possible')

    def test_thread_with_unknown_client_is_certain(self):
        self.make_intake('first', deal=self.deal, conversation='conv-3')
        facts = EmailFacts(client_id=None, conversation_id='conv-3', mailbox_connection_id=self.connection.pk)
        self.assertEqual(match_email(facts)['state'], 'certain')

    def test_two_certain_targets_ask_the_user(self):
        other = self.make_deal('Q-102152', 'Other package', reference='RFT-2026-001')
        state, found = self.kinds(EmailFacts(client_id=self.account.pk, reference='RFT-2026-001'))
        self.assertEqual(state, 'possible')
        self.assertEqual({found[code][0] for code in ('Q-102150', other.deal_code)}, {'possible'})

    def test_similar_name_and_scope_overlap_are_possible(self):
        self.attach(self.make_intake('sow', deal=self.deal), sha='d' * 64, text=SCOPE)
        incoming = self.make_intake('revised', subject='RE: Gas Compression - FEED')
        self.attach(incoming, sha='e' * 64, text=SCOPE + ' revised clause')
        result = match_email(facts_from_intake(incoming, {}, client_id=self.account.pk))
        self.assertEqual(result['state'], 'possible')
        self.assertEqual(sorted(result['matches'][0].signals), ['scope_overlap', 'similar_name'])

    def test_sender_contact_identifies_the_client(self):
        Contact.objects.create(client=self.account, first_name='Buyer', last_name='One', email='buyer@example.test')
        facts = facts_from_intake(self.make_intake('contact'), {})
        self.assertEqual(facts.client_id, self.account.pk)

    def test_detected_reference_needs_text_evidence(self):
        intake = self.make_intake('weak')
        self.assertEqual(facts_from_intake(intake, {'tender_reference': 'RFT-2026-001'}).reference, '')
        self.assertEqual(facts_from_intake(intake, {'tender_reference': 'RFT-2026-001', 'evidence': {
            'tender_reference': 'Tender RFT-2026-001'}}).reference, 'RFT-2026-001')


class AutoLinkTests(MatchingFixture):
    def test_reply_in_linked_thread_is_filed_automatically(self):
        self.make_intake('first', deal=self.deal, conversation='conv-9')
        reply = self.make_intake('reply', conversation='conv-9', subject='RE: clarification')
        self.assertEqual(auto_link_intake(reply.pk), self.deal)
        reply.refresh_from_db()
        self.assertEqual((reply.opportunity_id, reply.status, reply.reviewed_by), (self.deal.pk, 'converted', None))
        event = OpportunityAuditEvent.objects.get(event_type='opportunity_linked_from_email')
        self.assertIsNone(event.actor)
        self.assertEqual((event.data['match_method'], event.data['match_signals']), ('automatic', ['same_thread']))
        self.assertIsNone(auto_link_intake(reply.pk))  # already linked: no second audit
        self.assertEqual(OpportunityAuditEvent.objects.filter(event_type='opportunity_linked_from_email').count(), 1)

    def test_uncertain_email_stays_for_review_and_failures_never_raise(self):
        new = self.make_intake('unrelated', conversation='conv-new')
        self.assertIsNone(auto_link_intake(new.pk))
        with patch('apps.sales.email_opportunity_matching.match_email', side_effect=RuntimeError('boom')):
            self.assertIsNone(auto_link_intake(new.pk))
        new.refresh_from_db()
        self.assertEqual((new.status, new.opportunity_id), ('received', None))


@override_settings(ROOT_URLCONF='apps.sales.tests.test_mailbox_opportunities',
                   SALES_MICROSOFT_GRAPH_BASE_URL='https://graph.microsoft.com/v1.0')
class ApiTests(MatchingFixture):
    def test_mailbox_convert_blocks_new_vf_for_certain_match_until_reason(self):
        response = self.post(self.payload())
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data['code'], 'email_matches_opportunity')
        self.assertEqual((response.data['state'], response.data['matches'][0]['deal_code']), ('certain', 'Q-102150'))
        self.assertEqual(Deal.objects.count(), 1)
        accepted = self.post({**self.payload(), 'duplicate_override_reason': 'Separate package with its own RFT'})
        self.assertEqual(accepted.status_code, 201, accepted.data)
        event = OpportunityAuditEvent.objects.get(event_type='opportunity_created_from_email')
        self.assertEqual(event.data['email_match_override']['matched'], 'Q-102150')

    def test_matches_and_link_work_for_any_saved_email(self):
        self.make_intake('first', deal=self.deal, conversation='conv-5')
        intake = self.make_intake('second', conversation='conv-5', subject='Clarification 2')
        Deal.objects.filter(pk=self.deal.pk).update(stage='proposal')
        url = f'/api/v1/sales/email-intakes/{intake.pk}/'
        matches = self.client.get(url + 'opportunity-matches/')
        self.assertEqual(matches.status_code, 200, matches.data)
        self.assertEqual((matches.data['state'], matches.data['matches'][0]['reason']), ('certain', 'Same email thread'))
        detail = self.client.get(url)
        linked = self.client.post(url + 'link-opportunity/', {
            'opportunity': str(self.deal.pk), 'source_token': detail.data['source_token'],
            'classification_code': 'clarification', 'classification_confirmed': True,
        }, format='json')
        self.assertEqual(linked.status_code, 200, linked.data)
        intake.refresh_from_db()
        self.assertEqual(intake.opportunity_id, self.deal.pk)
        event = OpportunityAuditEvent.objects.get(event_type='opportunity_linked_from_email')
        self.assertEqual((event.actor, event.data['match_method']), (self.user, 'reviewed_match'))

    def test_link_rejects_an_opportunity_that_is_not_a_match(self):
        unrelated = self.make_deal('Q-102160', 'Unrelated study')
        intake = self.make_intake('third', conversation='conv-x')
        url = f'/api/v1/sales/email-intakes/{intake.pk}/'
        detail = self.client.get(url)
        response = self.client.post(url + 'link-opportunity/', {
            'opportunity': str(unrelated.pk), 'source_token': detail.data['source_token'],
            'classification_code': 'rfq', 'classification_confirmed': True,
        }, format='json')
        self.assertEqual(response.status_code, 409, response.data)
