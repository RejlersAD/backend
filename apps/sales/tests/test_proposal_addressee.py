"""The Technical Proposal covering letter takes its addressee from the same source as the sales
letters: the EOI letter's recipient (detected in the correspondence), else the CRM contact."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from apps.sales.models import Client, Contact, Deal, SalesLetter, SalesLetterTemplate
from apps.sales.technical_proposal_authoring import ADDRESSEE_PLACEHOLDER, letter_addressee
from apps.sales.tests.test_letters import seed_test_letter_templates

FAHAD = {'recipient_name': 'Fahad Al Qubaisi', 'recipient_title': '', 'recipient_company': 'Abu Dhabi National Oil Company',
         'recipient_address': 'Abu Dhabi, United Arab Emirates', 'recipient_email': 'faaalqubaisi@adnoc.ae'}


class ProposalAddresseeTests(TestCase):
    def setUp(self):
        seed_test_letter_templates()
        owner = get_user_model().objects.create_user(username='addressee-owner', email='owner@example.test')
        self.client_record = Client.objects.create(client_code='A-CLIENT', company_name='ADNOC', industry_type='oil_gas',
                                                   city='Abu Dhabi', country='United Arab Emirates', account_manager=owner)
        self.deal = Deal.objects.create(deal_code='Q-109143', deal_name='The Study & Feed', client=self.client_record,
                                        owner=owner, stage='proposal', bid_decision='bid')

    def letter(self, letterhead, status='draft', letter_type='eoi', age=0, body='Body'):
        letter = SalesLetter.objects.create(opportunity=self.deal, letter_type=letter_type, status=status,
                                            template=SalesLetterTemplate.objects.get(letter_type=letter_type),
                                            subject='EOI', body=body, custom_data={'letterhead': letterhead})
        SalesLetter.objects.filter(pk=letter.pk).update(generated_at=timezone.now() - timedelta(days=age))
        return letter

    def test_eoi_letter_recipient_is_the_addressee_without_a_crm_contact(self):
        self.letter(FAHAD)
        facts, provenance = letter_addressee(self.deal)
        self.assertEqual(facts['contact_person'], 'Fahad Al Qubaisi')
        self.assertEqual(facts['contact_details'], 'Abu Dhabi National Oil Company, Abu Dhabi, United Arab Emirates')
        self.assertEqual(facts['contact_email'], 'faaalqubaisi@adnoc.ae')
        self.assertIn('Expression of Interest letter', provenance['contact_person']['source'])

    def test_letter_recipient_is_taken_whole_and_wins_over_the_crm_contact(self):
        self.deal.client_contact = Contact.objects.create(client=self.client_record, first_name='Crm', last_name='Person',
                                                          job_title='Buyer', email='crm.person@adnoc.ae')
        self.deal.save()
        self.letter({**FAHAD, 'recipient_email': ''})
        facts, _ = letter_addressee(self.deal)
        self.assertEqual(facts['contact_person'], 'Fahad Al Qubaisi')
        self.assertEqual(facts['contact_email'], '')          # never the CRM person's email mixed in
        self.assertNotIn('Buyer', facts['contact_details'])

    def test_sent_letter_before_a_newer_draft_and_archived_or_unnamed_letters_ignored(self):
        self.letter({**FAHAD, 'recipient_name': 'Sent Person'}, status='sent', age=3)
        self.letter(FAHAD, status='draft', age=1)
        self.letter({**FAHAD, 'recipient_name': 'Archived Person'}, status='archived')
        self.assertEqual(letter_addressee(self.deal)[0]['contact_person'], 'Sent Person')
        SalesLetter.objects.filter(status='sent').update(status='archived')
        self.letter({**FAHAD, 'recipient_name': ''})          # no named recipient: not a source
        self.assertEqual(letter_addressee(self.deal)[0]['contact_person'], 'Fahad Al Qubaisi')

    def test_crm_contact_then_placeholder(self):
        self.assertEqual(letter_addressee(self.deal)[0]['contact_person'], ADDRESSEE_PLACEHOLDER)
        self.assertEqual(letter_addressee(self.deal)[1]['contact_person']['source'], 'Not found')
        self.deal.client_contact = Contact.objects.create(client=self.client_record, first_name='Crm', last_name='Person',
                                                          email='crm.person@adnoc.ae')
        self.deal.save()
        facts, provenance = letter_addressee(self.deal)
        self.assertEqual((facts['contact_person'], provenance['contact_person']['source']), ('Crm Person', 'CRM client contact'))
        self.assertEqual(facts['salutation'], 'Dear Crm Person,')

    def test_greeting_follows_the_same_source_as_the_addressee(self):
        self.assertEqual(letter_addressee(self.deal)[0]['salutation'], '')     # nobody known: template greeting
        self.letter(FAHAD, body='Dear Sir,\n\nThank you for your interest.')
        facts, provenance = letter_addressee(self.deal)
        self.assertEqual(facts['salutation'], 'Dear Fahad Al Qubaisi,')        # generic EOI greeting: by name, no title assumed
        self.assertIn('addressee name', provenance['salutation']['source'])
        self.letter(FAHAD, body='Dear Mr. Al Qubaisi,\n\nThank you for your interest.', age=-1)
        facts, provenance = letter_addressee(self.deal)
        self.assertEqual(facts['salutation'], 'Dear Mr. Al Qubaisi,')          # the EOI letter's own named greeting
        self.assertIn('its greeting', provenance['salutation']['source'])
