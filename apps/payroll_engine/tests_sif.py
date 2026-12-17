"""SIF bank file, and details that payroll reads from the profile. Every person and number is made up."""
from datetime import date, datetime, timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model

from apps.hr_core.models import EmployeeMaster
from apps.rbac.models import EngineerProfile, ProfileDocument
from apps.rbac.profile_config import get_document_types_for_profile

from .models import PayrollAdjustment, Payslip
from .services.payments import compliance_findings, payment_records
from .services.profile_records import certificate_status
from .services.run_generator import generate_monthly_run
from .services.sif import SifError, build_sif, valid_iban
from .test_support import active_profile
from .tests_pay_options import MID, PayOptionTestCase

EMPLOYER = {'PAYROLL_WPS_EMPLOYER_ID': '965625', 'PAYROLL_WPS_BANK_ROUTING_CODE': '802420101'}
NOW = datetime(2099, 12, 28, 16, 30, 5)


def iban(account):
    body = f'024{account:016d}'
    return f"AE{98 - int(body + '101400') % 97:02d}{body}"


class SifTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        switch = mock.patch.dict('os.environ', EMPLOYER)
        switch.start()
        self.addCleanup(switch.stop)

    def worker(self, code, number, **extra):
        return self.person(code, **{'payroll_mol_no': str(number), 'payroll_routing_code': '802420101',
                                    'iban': iban(number), 'payroll_basic': '3000', **extra})

    def item(self, person, code, amount, kind='earning'):
        PayrollAdjustment.objects.create(employee_id=person.pk, target_year=2099, target_month=12, kind=kind,
                                         component_code=code, label=code, amount=amount)

    def file(self, run):
        name, content = build_sif(run, 'WPS-2099-12-1', now=NOW)
        return name, [line.split(',') for line in content.decode('ascii').split('\r\n')[:-1]]

    def test_layout(self):
        one = self.worker('A', 915012345663, payroll_housing='1000')
        self.item(one, 'overtime', 200)
        self.item(one, 'leave_payout', 300)
        self.item(one, 'bonus', 50)
        self.item(one, 'fine', 100, 'deduction')
        self.worker('B', 915012345664, joined=MID)
        name, lines = self.file(self.build())
        self.assertEqual(name, '0000000965625991228163005.SIF')
        self.assertEqual(lines[0], ['EDR', '00915012345663', '802420101', iban(915012345663), '2099-12-01', '2099-12-31',
                                    '31', '3900.00', '550.00', '0'])
        self.assertEqual(lines[1], ['EVP', '00915012345663', '802420101', '0.00', '0.00', '0.00', '0.00', '200.00', '50.00', '300.00'])
        self.assertEqual(lines[2][4:], ['2099-12-15', '2099-12-31', '17', '3000.00', '0.00', '0'])
        self.assertEqual(lines[3], ['SCR', '0000000965625', '802420101', '2099-12-28', '1630', '122099', '2', '7450.00', 'AED', 'WPS-2099-12-1'])
        self.assertTrue(all(len(line) == 10 for line in lines))

    def test_totals_always_match_net_pay(self):
        one = self.worker('A', 1)
        self.item(one, 'bonus', 500)
        self.item(one, 'fine', '3333.33', 'deduction')  # larger than the fixed pay
        self.leave('A', 'unpaid', date(2099, 12, 1), date(2099, 12, 1))
        run = self.build()
        _, lines = self.file(run)
        self.assertEqual(D(lines[0][7]) + D(lines[0][8]), Payslip.objects.get().net_payable)
        self.assertEqual(sum(map(D, lines[1][3:])), D(lines[0][8]))
        self.assertGreaterEqual(min(D(lines[0][7]), D(lines[0][8])), 0)
        self.assertEqual(D(lines[-1][7]), run.total_net)

    def test_wrong_details_are_named_not_sent(self):
        self.worker('A', 1, payroll_mol_no='')
        self.worker('B', 2, payroll_routing_code='12')
        self.worker('C', 3, iban=iban(3)[:-1] + 'X')
        with self.assertRaises(SifError) as caught:
            self.file(self.build())
        for text in ('number: A', 'code: B', 'IBAN: C'):
            self.assertIn(text, str(caught.exception))

    def test_shared_labour_card_number_is_refused(self):
        self.worker('A', 1)
        self.worker('B', 2, payroll_mol_no='0001')
        with self.assertRaisesMessage(SifError, 'same labour card'):
            self.file(self.build())

    def test_iban_check_number(self):
        good = iban(123)
        self.assertTrue(valid_iban(good))
        self.assertFalse(valid_iban(good[:-1] + str((int(good[-1]) + 1) % 10)))
        self.assertFalse(valid_iban('GB' + good[2:]))


class ProfileRecordTests(PayOptionTestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_user(username='me', email='me@example.test')
        self.profile = active_profile(self.user)
        self.sample = self.person('ME', user=self.user, payroll_basic='5000', skill_level=2, payroll_mol_no='1')

    def document(self, kind, status='pending', **extra):
        return ProfileDocument.objects.create(user_profile=self.profile, document_type=kind, verification_status=status,
                                              document_file='made-up.pdf', **extra)

    def status(self):
        return certificate_status([self.user.pk, None]).get(self.user.pk)

    def test_certificates_come_from_the_profile(self):
        yesterday = date.today() - timedelta(days=1)
        self.assertIsNone(self.status())
        EngineerProfile.objects.update_or_create(user_profile=self.profile, defaults={
            'certifications': [{'name': 'Old', 'expiry_date': '2001-01-01'}]})
        self.document('degree', 'rejected')
        self.document('degree', 'verified', expiry_date=yesterday)
        self.document('passport', 'verified')
        self.assertIsNone(self.status())
        EngineerProfile.objects.filter(user_profile=self.profile).update(certifications=[{'name': 'PMP', 'expiry_date': ''}])
        self.assertEqual(self.status(), 'listed')
        self.document('degree')
        self.assertEqual(self.status(), 'waiting')
        self.document('degree', 'verified')
        self.assertEqual(self.status(), 'verified')

    def test_report_shows_the_status_but_does_not_change_the_count(self):
        data = self.proposal('emiratisation').data
        self.assertEqual((data['company']['skilled'], data['company']['skilled_unverified']), (1, 1))
        self.document('degree', 'verified')
        data = self.proposal('emiratisation').data
        self.assertEqual((data['company']['skilled'], data['company']['skilled_unverified'], data['people'][0]['certificate']),
                         (1, 0, 'verified'))

    def test_employees_can_add_their_degree_in_documents(self):
        self.assertIn('degree', [kind['code'] for kind in get_document_types_for_profile()])

    def test_verified_emirates_id_is_not_asked_twice(self):
        run = self.build()
        missing = lambda: [f['code'] for f in compliance_findings(run) if f['code'] == 'missing_emirates_id']
        self.document('emirates_id', document_number='784-0000')
        self.assertEqual(len(missing()), 1)  # HR has not verified it yet
        ProfileDocument.objects.update(verification_status='verified')
        self.assertEqual(missing(), [])
        self.assertEqual(payment_records(run, 'wps')[0]['emirates_id'], '784-0000')
        EmployeeMaster.objects.filter(pk=self.sample.pk).update(payroll_emirates_id='784-1111')
        self.assertEqual(payment_records(run, 'wps')[0]['emirates_id'], '784-1111')  # payroll's own number wins
