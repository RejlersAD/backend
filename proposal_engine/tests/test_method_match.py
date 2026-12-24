"""Method matching (applicability, not keywords) and three-level response validation.

Every tender sentence and method here is invented for the test (no client document or tender text).
The methods are small, made-up method library entries of four kinds of work, so the tests prove the
logic is general, not tied to one tender or discipline.
"""
import unittest

from proposal_engine.method_match import (
    ACTIVITY, ADMIN, DOCUMENTS, HSE, PERSONNEL, QUALITY, REPORTING, client_names, duty_action, elements, match,
    requirement_type, substance, tidy_wording)
from proposal_engine.response_check import ANSWERED, NEEDS_CHECKING, PARTIAL, assess, check_responses

STUDY_METHOD = {
    'steps': [
        ['Study basis', 'Agree the scope, data, assumptions and acceptance criteria with {client}.', 'Study basis note'],
        ['Data collection', 'Collect and verify the input data; visit the site where the study needs it.', 'Data register'],
        ['Workshops', 'Chair the hazard workshops with the {client} teams and record every action.', 'Workshop records'],
        ['Dispersion modelling', 'Model gas dispersion and fire consequences with validated software.', 'Consequence results'],
        ['Final report', 'Answer the comments and issue the final report with its native files.', 'Final study report'],
    ],
    'roles': [['Study manager', 'Single point of contact for {client}; plans and controls the studies'],
              ['Technical lead', 'Checks every calculation and report before issue']],
    'checks': ['Input data verified and recorded in the data register',
               'Every report reviewed by the technical lead before issue'],
    'communication': [['Progress meeting', 'Every two weeks', 'Progress, data gaps, risks and open actions']],
    'document_control': ['Reports are numbered and revised under the {client} document control procedure.'],
    'hse': [['Site visits', 'All site visits under the {client} site rules, permits and escort']],
}
DRAFTING_METHOD = {
    'steps': [
        ['Site verification', 'Survey the installations under the permit rules and confirm the mark-ups.', 'Verified mark-ups'],
        ['Drafting', 'Update the CAD drawings from the verified mark-ups in the client drafting standard.', 'Updated drawings'],
        ['Checking', 'A senior designer checks each drawing against the mark-up and related drawings.', 'Check record'],
    ],
    'checks': ['Drawing checked against the mark-up and all cross-referenced drawings'],
    'document_control': ['Drawing numbers, revision codes and title blocks follow the client numbering rules.'],
}
INSPECTION_METHOD = {
    'steps': [
        ['Inspection plan', 'Agree the equipment list, inspection basis and criteria with {client}.', 'Inspection plan'],
        ['Thickness survey', 'Measure wall thickness by ultrasonic testing at the agreed locations.', 'Thickness readings'],
        ['Assessment', 'Assess remaining life and corrosion rates from the readings.', 'Integrity assessment'],
    ],
    'checks': ['Field records complete and traceable to the equipment tag'],
}
STAFFING_METHOD = {
    'steps': [['Candidate selection', 'Screen candidates against each job description and interview them.', 'Shortlist']],
    'roles': [['HR coordinator', 'Mobilisation, timesheets, leave and welfare of the personnel']],
}


def items(method, client='Acme Petrochemicals (APC)'):
    return elements(method, lambda text: text.replace('{client}', client))


class RequirementTypeTests(unittest.TestCase):
    def test_types_follow_what_the_requirement_asks(self):
        cases = {
            'The Consultant shall conduct hazard workshops and prepare the workshop report.': ACTIVITY,
            'The Contractor shall submit monthly progress reports covering work done and planned.': REPORTING,
            'All personnel shall be proficient in spoken and written English.': PERSONNEL,
            'All site visits shall be carried out under the permit to work system.': HSE,
            'Each report shall be checked by a qualified reviewer before submission.': QUALITY,
            'Final drawings shall be provided as native files and PDF.': DOCUMENTS,
            'The Contractor shall arrange catering for workshop attendees.': ADMIN,
        }
        for text, kind in cases.items():
            self.assertEqual(requirement_type(text), kind, text)

    def test_a_meeting_named_only_on_the_side_does_not_make_a_reporting_duty(self):
        side = ('After award, the Contractor shall conduct a detailed site visit for data gathering after the '
                'kick-off meeting and deliver a short presentation of the findings.')
        self.assertEqual(requirement_type(side), ACTIVITY)
        for text in ('The Contractor shall attend weekly progress meetings with the client.',
                     'Minutes of meeting shall be prepared and issued within two days.',
                     'Status report shall be submitted on a monthly basis.',
                     'The Contractor shall arrange a meeting after each draft report to discuss comments.',
                     'Following presentations shall be given to the client at each stage.'):
            self.assertEqual(requirement_type(text), REPORTING, text)


class ApplicabilityTests(unittest.TestCase):
    def test_a_specific_activity_gets_its_own_step_with_output_and_how(self):
        found = match('The Consultant shall chair hazard workshops with the client teams.', items(STUDY_METHOD),
                      ['Acme'])
        self.assertEqual(found['elements']['step']['fields']['name'], 'Workshops')
        self.assertIn('Output: Workshop records.', substance(found['elements']['step']))

    def test_the_same_activity_in_another_discipline_gets_that_discipline_step(self):
        found = match('The Contractor shall update the existing CAD drawings from the site mark-ups.',
                      items(DRAFTING_METHOD), [])
        self.assertEqual(found['elements']['step']['fields']['name'], 'Drafting')
        found = match('The Contractor shall perform ultrasonic thickness measurements at the agreed locations.',
                      items(INSPECTION_METHOD), [])
        self.assertEqual(found['elements']['step']['fields']['name'], 'Thickness survey')

    def test_an_unrelated_method_is_never_attached(self):
        # Shares only generic words with the study method: nothing applies, nothing is forced in.
        self.assertEqual(match('The Contractor shall perform ultrasonic thickness measurements on piping.',
                               items(STUDY_METHOD), [])['elements'], {})
        self.assertEqual(match('The Consultant shall chair hazard workshops with the client teams.',
                               items(DRAFTING_METHOD), [])['elements'], {})

    def test_disagreeing_actions_are_not_matched_on_shared_words(self):
        # "verify against mark-ups" is a check, not the drafting step that produces drawings.
        found = match('As-built drawings shall be verified against approved mark-ups and site conditions.',
                      items(DRAFTING_METHOD), [])
        self.assertEqual(found['type'], QUALITY)
        self.assertEqual(found['elements']['check']['kind'], 'check')

    def test_types_get_only_the_element_they_need(self):
        study = items(STUDY_METHOD)
        reporting = match('The Consultant shall attend a progress meeting covering risks and open actions.', study, [])
        self.assertEqual(list(reporting['elements']), ['communication'])
        personnel = match('The Consultant shall nominate a study manager as single point of contact.', study, [])
        self.assertEqual(personnel['elements']['role']['fields']['name'], 'Study manager')
        site = match('All site visits shall be made under the site rules and permits.', study, [])
        self.assertEqual(list(site['elements']), ['hse'])
        admin = match('The Consultant shall arrange catering for workshop attendees.', study, [])
        self.assertEqual(admin['elements'], {})

    def test_a_document_rule_follows_the_main_subject_not_side_words(self):
        method = {**DRAFTING_METHOD,
                  'document_control': ['Drawing numbers, revision codes and title blocks follow the numbering rules.',
                                       'Every issue goes with a transmittal; every comment sheet is logged.',
                                       'Native files and PDFs are kept in the project document system.',
                                       'Superseded revisions are archived; only the current revision is used.']}
        found = match('A separate transmittal shall be prepared for each discipline listing every drawing number '
                      'and title.', items(method), [])
        self.assertIn('transmittal', found['elements']['document_control']['text'])

    def test_words_that_only_look_like_actions_do_not_decide(self):
        # "meet the job descriptions" is not a meeting; "perform" says only that work is done.
        found = match('The Contractor shall provide qualified candidates who meet the attached job descriptions.',
                      items({**STAFFING_METHOD, 'qa': ['Candidate checks of qualifications and references before '
                                                        'submission']}), [])
        self.assertEqual(found['type'], PERSONNEL)
        # Personnel is answered by a role; a quality rule is not forced in on a shared word.
        self.assertEqual(found['elements'], {})
        # "verified" changes in a drafting step are not the subject of a quality-system requirement.
        self.assertNotIn('step', match('All deliverables shall be independently reviewed, verified and approved.',
                                       items(DRAFTING_METHOD), [])['elements'])

    def test_one_incidental_shared_word_does_not_attach_a_rule(self):
        method = {**STUDY_METHOD, 'qa': ['A project quality plan issued within the mobilisation period']}
        found = match('The Consultant shall arrange transport for the mobilisation of its personnel.', items(method), [])
        self.assertNotIn('qa', found['elements'])

    def test_a_duration_is_a_schedule_rule(self):
        self.assertEqual(requirement_type('Allow fifteen (15) working days for the review of each batch.'), 'schedule')

    def test_a_tie_attaches_nothing(self):
        tied = {'checks': ['Calculation reviewed before issue', 'Calculation reviewed after issue']}
        self.assertEqual(match('Each calculation shall be reviewed by a second engineer.', items(tied), [])['elements'], {})


class DutyActionTests(unittest.TestCase):
    def test_duties_become_rejlers_actions(self):
        self.assertEqual(duty_action('The CONSULTANT shall prepare the risk register.', 'Acme'),
                         'Prepare the risk register')
        self.assertEqual(duty_action('As-built documents shall be verified against the mark-ups.', 'Acme'),
                         'Ensure that as-built documents are verified against the mark-ups')
        self.assertEqual(duty_action('Each report shall cover the work completed.', 'Acme'),
                         'Ensure that each report covers the work completed')

    def test_client_duties_conditions_and_negations_stay_with_a_person(self):
        client = 'Acme Petrochemical Company (APC)'
        for text in ('APC shall provide one week of notice before a shutdown.',
                     'Turnaround services, APC shall provide one month of notice.',
                     'The Company shall issue the base data.',
                     'If requested, the Consultant shall attend site meetings.',
                     'Drawings shall not be issued without approval.'):
            self.assertEqual(duty_action(text, client), '', text)

    def test_tender_wording_is_tidied_without_changing_what_it_says(self):
        client = 'Acme Petrochemical Company (APC)'
        cases = {
            # the duty's own heading goes; a bare singular subject gets its article; a lost slash and article
            'Reporting outline: Status report shall be submitted on weekly monthly basis.':
                'Ensure that the status report is submitted on a weekly/monthly basis',
            # a heading that "this" stands for names the subject
            'Safety plan: This shall cover the following: incidents, audits and drills.':
                'Ensure that the safety plan covers the following: incidents, audits and drills',
            # defined terms in capitals read as defined terms; parties by name; acronyms stay
            'SERVICES shall be considered complete after handover of all deliverables under the CONTRACT.':
                'Ensure that the Services are considered complete after handover of all deliverables under the Contract',
            'CONTRACTOR PERSONNEL shall be available for night shifts.':
                'Ensure that Rejlers personnel are available for night shifts',
            'Following presentations on HAZOP and SIL shall be given to COMPANY.':
                f'Ensure that the following presentations on HAZOP and SIL are given to {client}',
            # a pronoun subject agrees; a common misspelling of a meeting name is corrected
            'Where earlier models exist, they shall be reused.':
                'Ensure that where earlier models exist, they are reused',
            'Awarded CONTRACTOR shall survey the pipe racks after the kick of meeting.':
                'Survey the pipe racks after the kick-off meeting',
            # a tender's own article and plural subjects are kept as they are
            'The drawing register shall be updated weekly.': 'Ensure that the drawing register is updated weekly',
            'All native files shall be issued in DWG.': 'Ensure that all native files are issued in DWG',
            'MoM of each workshop shall be issued to COMPANY.': f'Ensure that MoM of each workshop is issued to {client}',
        }
        for text, expected in cases.items():
            self.assertEqual(duty_action(text, client), expected, text)

    def test_scope_work_items_get_the_same_wording(self):
        self.assertEqual(tidy_wording('Upon award of CONTRACT, visit the plant after the kick of meeting', 'APC'),
                         'Upon award of Contract, visit the plant after the kick-off meeting')
        self.assertEqual(tidy_wording('Submit the HAZOP report to COMPANY', 'APC'), 'Submit the HAZOP report to APC')
        self.assertEqual(tidy_wording('', 'APC'), '')

    def test_a_line_in_capitals_is_kept_as_it_is(self):
        self.assertNotIn('Piping', duty_action('THE CONTRACTOR SHALL PREPARE THE PIPING LAYOUT AND ISSUE IT.', 'APC'))

    def test_client_names_include_the_short_name(self):
        self.assertEqual(client_names('Acme Petrochemical Company (APC) LLC'),
                         ['Acme Petrochemical Company (APC) LLC', 'APC'])


class ValidationTests(unittest.TestCase):
    REQ = 'The Consultant shall chair hazard workshops with the client teams and record every action.'

    def test_a_restatement_is_only_partly_addressed(self):
        self.assertEqual(assess(self.REQ, 'Rejlers will: chair hazard workshops with the client teams and record '
                                          'every action.'), PARTIAL)

    def test_an_answer_with_approach_is_addressed(self):
        answer = ('Chair the hazard workshops with the client teams, recording each action in the workshop register '
                  'and reviewing it with the technical lead. Rejlers will: chair hazard workshops and record every action.')
        self.assertEqual(assess(self.REQ, answer), ANSWERED)

    def test_a_requirement_with_several_duties_needs_each(self):
        requirement = ('The Consultant shall model gas dispersion for each unit; the Consultant shall prepare the '
                       'emergency escape analysis for each building.')
        half = ('Rejlers models gas dispersion for each unit with validated software, checked by the technical lead '
                'before issue.')
        self.assertEqual(assess(requirement, half), PARTIAL)
        rows = [{'id': 'R1', 'requirement_text': requirement, 'response_type': ACTIVITY}]
        both = {'s1': [half, 'Rejlers prepares the emergency escape analysis for each building using the agreed '
                             'layouts, checked by the technical lead before issue.']}
        self.assertEqual(check_responses(rows, both)['R1']['status'], ANSWERED)

    def test_answer_ids_alone_are_not_evidence(self):
        rows = [{'id': 'R1', 'requirement_text': self.REQ}]
        unrelated = {'s1': ['Rejlers will prepare the monthly invoice and the timesheets for every month.']}
        self.assertEqual(check_responses(rows, unrelated)['R1']['status'], NEEDS_CHECKING)

    def test_a_simple_administrative_rule_needs_only_the_commitment(self):
        rule = 'The Consultant shall arrange catering for the workshop attendees.'
        self.assertEqual(assess(rule, 'Rejlers will arrange catering for the workshop attendees.'), ANSWERED)


if __name__ == '__main__':
    unittest.main()
