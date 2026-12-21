"""Reading a package's own scope document (no AI). Invented documents only: no client or tender text.

A scope document's cover sheet, revision table, contents list and abbreviations are not its scope;
section numbers printed on their own line still make numbered headings; numbered sub-sections
stay in the scope section they belong to.
"""
import unittest

from proposal_engine.scope_reader import as_commitment, read_scope

COVER = """ENGINEERING DIVISION
UPGRADE OF COOLING WATER PUMPS AT NORTH PLANT
Document No. :
55-01-93-0601
SCOPE OF WORK
1
04/18/2025
Issued for Tender
A
03/14/2025
Issued for Review
REV.
DATE
ORIGINATOR
REVIEWED
APPROVED
DESCRIPTION"""

CONTENTS = """TABLE OF CONTENTS
1.0
INTRODUCTION ............................................................ 3
1.1
ABBREVIATIONS ........................................................... 3
2.0
SCOPE OF SERVICES ....................................................... 4
2.1
CIVIL ................................................................... 4
3.0
DELIVERABLES ............................................................ 5"""

INTRODUCTION = """1.0
INTRODUCTION
The cooling water pumps at the North Plant have reached the end of their design life.
1.1
ABBREVIATIONS
AIMS
Asset Integrity Management System
CW
Cooling Water"""

SERVICES = """2.0
SCOPE OF SERVICES
The CONSULTANT shall carry out a site survey of the existing pumps.
The CONSULTANT shall note that all proposed staff are subject to interview.
2.1
CIVIL
The CONSULTANT shall develop the foundation drawings for the new pumps.
3.0
DELIVERABLES
Pump datasheets
Foundation drawings"""


def texts(scope, subject):
    return ' | '.join(item['text'] for item in scope[subject])


class FrontMatterTests(unittest.TestCase):
    def setUp(self):
        self.scope = read_scope([(1, COVER), (2, CONTENTS), (3, INTRODUCTION), (4, SERVICES)])

    def test_scope_of_services_holds_the_scope_not_the_cover_sheet_or_contents(self):
        work = texts(self.scope, 'work')
        self.assertIn('site survey of the existing pumps', work)
        self.assertIn('foundation drawings for the new pumps', work)   # "2.1 CIVIL" stays in the scope section
        for cover_text in ('Issued for Tender', 'ORIGINATOR', 'TABLE OF CONTENTS', '.....', 'REV.'):
            self.assertNotIn(cover_text, work)

    def test_section_numbers_on_their_own_line_make_the_headings(self):
        self.assertEqual([(h['heading'], h['subject']) for h in self.scope['headings']],
                         [('INTRODUCTION', 'background'), ('SCOPE OF SERVICES', 'work'), ('DELIVERABLES', 'deliverables')])

    def test_abbreviations_are_not_objectives(self):
        # "AIMS" in the abbreviations table is an entry, not an "Aims" heading.
        self.assertEqual(self.scope['objectives'], [])
        self.assertNotIn('Asset Integrity', texts(self.scope, 'background'))

    def test_a_notice_to_the_consultant_is_not_work(self):
        self.assertEqual(as_commitment('The CONSULTANT shall note that all proposed staff are subject to interview.', 'NWP'), '')
        self.assertEqual(as_commitment('The CONSULTANT shall carry out a site survey of the existing pumps.', 'NWP'),
                         'Carry out a site survey of the existing pumps')


class ChapterNumberTests(unittest.TestCase):
    def test_whole_chapter_numbers_on_their_own_line_and_table_rows_and_values(self):
        pages = [(1, """1
INTRODUCTION
The plant has two cooling water pump trains.
2
SCOPE OF WORK
The CONTRACTOR shall replace the motor of each pump.
3.
PUMP-3
48 V / 100 A
3
DELIVERABLES
Motor datasheets""")]
        scope = read_scope(pages)
        self.assertEqual([h['heading'] for h in scope['headings']], ['INTRODUCTION', 'SCOPE OF WORK', 'DELIVERABLES'])
        self.assertIn('replace the motor of each pump', texts(scope, 'work'))
        self.assertIn('Motor datasheets', texts(scope, 'deliverables'))


class SubSectionTests(unittest.TestCase):
    def test_numbered_sub_sections_and_lists_stay_in_their_scope_section(self):
        pages = [(1, """4.0
GENERAL SCOPE OF SERVICES
The CONSULTANT shall perform the complete FEED.
4.1
FACILITIES OVERVIEW
The plant has two pump trains.
1. Physical Works: Replace the Strainers (Train A)
2. Physical Works: Add Two Flow Sensors
4.2
DESIGN LIFE
Design life of new facilities is 30 years.
5.0
DETAILED SCOPE OF SERVICES
5.1
SCOPE OF SERVICES
The CONSULTANT shall collect the as-built drawings.
5.2
INSTRUMENTATION & CONTROL
The CONSULTANT shall design the new flow transmitters.
6.0
CODES AND STANDARDS
The CONSULTANT shall comply with the latest standards.""")]
        scope = read_scope(pages)
        background, work = texts(scope, 'background'), texts(scope, 'work')
        self.assertIn('Add Two Flow Sensors', background)
        self.assertIn('30 years', background)
        self.assertIn('collect the as-built drawings', work)
        self.assertIn('design the new flow transmitters', work)   # "5.2 I&C" after "5.1 SCOPE OF SERVICES"
        self.assertNotIn('latest standards', work)                # a new chapter ends the scope section


class InputListTests(unittest.TestCase):
    def test_a_list_of_the_work_inputs_is_not_work(self):
        pages = [(1, """3.0
SCOPE OF SERVICES
The starting point for the design work is:
▪
The client's process data sheets.
▪
Manufacturer record books of the existing pumps.
The CONSULTANT shall size the replacement pumps.
Plot plans shall include multidiscipline input to optimise them with respect to issues such as:
▪
Safe distance between equipment.""")]
        scope = read_scope(pages)
        work, inputs = texts(scope, 'work'), texts(scope, 'interfaces')
        self.assertIn('size the replacement pumps', work)
        self.assertIn('Safe distance between equipment', work)      # "input to optimise" is not an input list
        self.assertNotIn('starting point', work + inputs)
        self.assertNotIn('Manufacturer record books', work)
        self.assertIn('Manufacturer record books of the existing pumps', inputs)


class PartHeaderTests(unittest.TestCase):
    def test_a_header_printed_only_on_the_scope_part_pages_is_not_content(self):
        # A scope part of a longer file: its own header on its pages, other pages without it.
        header = 'Annex-B\nScope of Work\nRFQ: X-11, Scope of Work\n'
        pages = [(10, header + '1\nSCOPE OF WORK\nThe CONTRACTOR shall survey the cable routes.'),
                 (11, header + 'The CONTRACTOR shall update the single line diagrams.'),
                 (12, header + '2\nDELIVERABLES\nCable schedule\nScope of Work\nSurvey report'),
                 (13, header + 'Load list')]
        pages += [(20 + n, f'JOB DESCRIPTION {n}\nThe draftsman holds a diploma in drafting.') for n in range(6)]
        scope = read_scope(pages)
        work, deliverables = texts(scope, 'work'), texts(scope, 'deliverables')
        self.assertIn('survey the cable routes', work)
        self.assertIn('update the single line diagrams', work)
        self.assertNotIn('Annex-B', work + deliverables)
        self.assertNotIn('RFQ', work + deliverables)
        self.assertIn('Survey report', deliverables)
        self.assertIn('Scope of Work', deliverables)   # the same words in the body, once on the page, stay


class SignatoryListTests(unittest.TestCase):
    def test_the_people_who_sign_are_not_deliverables(self):
        pages = [(1, """1
DELIVERABLES
All drawings shall be issued as As-Built and signed
by the following:
1.  The installation contractor.
2.  The site supervisor.
Cable schedule
Survey report""")]
        deliverables = texts(read_scope(pages), 'deliverables')
        self.assertNotIn('site supervisor', deliverables)
        self.assertNotIn('installation contractor', deliverables)
        self.assertIn('Cable schedule', deliverables)
        self.assertIn('Survey report', deliverables)


class TitleCaseChapterTests(unittest.TestCase):
    def test_title_case_chapters_but_not_revision_cells_or_table_rows(self):
        pages = [(1, """1
Issued for Tender
1
Introduction
The terminal has two loading berths.
2
Scope of Work
The CONTRACTOR shall survey the cable routes.
3
Deliverables
1
Cable schedule
2
Load list
3
Demolition Layouts""")]
        scope = read_scope(pages)
        self.assertEqual([h['heading'] for h in scope['headings']], ['Introduction', 'Scope of Work', 'Deliverables'])
        self.assertIn('Demolition Layouts', texts(scope, 'deliverables'))   # row 3 of the table, not chapter 4

    def test_a_clause_number_on_its_own_line_starts_an_item(self):
        pages = [(1, """2.0
SCOPE OF WORK
2.1
The CONTRACTOR shall survey the cable routes
2.2
The CONTRACTOR shall update the single line diagrams""")]
        work = read_scope(pages)['work']
        self.assertEqual(len(work), 2)


class DeliverableListTests(unittest.TestCase):
    def read(self, body):
        # (a duration chapter, so only the deliverables list is read: no sentence fallback)
        return texts(read_scope([(1, '1\nSCOPE OF WORK\nThe CONTRACTOR shall survey the plant.\n2\nDELIVERABLES\n' + body
                                  + '\n3\nDURATION\nThe work shall be completed within 12 months.')]), 'deliverables')

    def test_file_formats_and_lead_ins_are_not_deliverables(self):
        found = self.read("""All drawings shall be issued in the following formats:
• PDF
• AutoCAD DWG
Survey report
The CONTRACTOR shall provide:
• Cable schedule""")
        self.assertNotIn('AutoCAD', found)
        self.assertNotIn('shall provide', found)
        self.assertIn('Survey report', found)
        self.assertIn('Cable schedule', found)

    def test_a_word_wrapped_onto_its_own_line_stays_in_its_sentence(self):
        found = self.read("""The CONTRACTOR shall upload the native drawing files to the project SharePoint / One
Drive
Survey report""")
        self.assertIn('SharePoint / One Drive', found)
        self.assertIn(' | Survey report', found)

    def test_a_document_named_as_a_rule_is_not_a_deliverable(self):
        pages = [(1, """SCOPE OF WORK
The Contractor shall provide the drafting services in accordance with the drawing schedule agreed.
The Contractor shall submit a monthly progress report.""")]
        found = texts(read_scope(pages), 'deliverables')
        self.assertIn('monthly progress report', found)
        self.assertNotIn('drawing schedule', found)


class DeliverableNameTests(unittest.TestCase):
    def test_admin_requests_are_not_outputs_and_meetings_are_not_part_of_a_report_name(self):
        from proposal_engine.scope_reader import deliverable_name

        scope = read_scope([(1, 'DELIVERABLES\nThe contractor shall submit a request for drawings.\n'
                               'The contractor shall submit a progress report and arrange a review meeting.')])
        self.assertEqual([deliverable_name(row['text']) for row in scope['deliverables']], ['Progress report'])

    def test_names_without_clause_number_verb_recipient_or_trailing_clause(self):
        from proposal_engine.scope_reader import deliverable_name

        self.assertEqual(deliverable_name('3.10 The CONTRACTOR shall submit all as-built drawings to COMPANY for approval'),
                         'As-built drawings')
        self.assertEqual(deliverable_name('Monthly reports shall include progress and look-ahead'), 'Monthly reports')
        self.assertEqual(deliverable_name('Request to NWP specifying the missing documents'),
                         'Request to NWP specifying the missing documents')
        long = ('Dynamic hydraulic study report of the cooling water network for all transient cases, including the '
                'surge vessel sizing and the pump trip cases')
        self.assertEqual(deliverable_name(long), 'Dynamic hydraulic study report of the cooling water network for all '
                                                 'transient cases')
        listed = ('Inspection report for each tank, including but not limited to shell, roof, bottom and nozzles of '
                  'the tank and its foundation')
        self.assertEqual(deliverable_name(listed), listed)   # a list of names is not cut
        name = deliverable_name('Survey report ' + 'with photographs of each pipe rack ' * 8)
        self.assertLessEqual(len(name), 200)
        self.assertTrue(name.endswith('rack') or name.endswith('pipe') or name.split()[-1].isalpha())
        self.assertIn(name.split()[-1], 'Survey report with photographs of each pipe rack'.split())


class StatementTests(unittest.TestCase):
    def test_party_possessives_and_access_list_preserve_the_required_permission(self):
        from proposal_engine.scope_reader import as_statement, as_commitment

        self.assertEqual(as_statement("The CONTRACTOR's name shall appear on each badge.", 'NWP'),
                         "Rejlers' name will appear on each badge.")
        self.assertEqual(as_commitment('The CONSULTANT shall provide a list of personals that requires '
                                       'read and write access to the register.', 'NWP'),
                         'Provide a list of personnel who require read and write access to the register')

    def test_recommendation_does_not_become_a_firm_commitment(self):
        from proposal_engine.scope_reader import as_statement

        self.assertEqual(as_statement('The CONTRACTOR should also provide site support', 'NWP'),
                         'The tender recommends that Rejlers also provide site support.')
        self.assertEqual(as_statement('The CONTRACTOR shall provide site support', 'NWP'),
                         'Rejlers will provide site support.')

    def test_vague_objective_is_rewritten_without_changing_the_source_problem(self):
        from proposal_engine.scope_reader import as_statement

        self.assertEqual(
            as_statement('Fragmented processes constrain the ability to leverage group-wide synergies.', 'NWP'),
            'Fragmented processes constrain group-wide standardization and coordination.',
        )
        self.assertEqual(
            as_statement('The template accelerates deployment by leveraging existing configurations.', 'NWP'),
            'The template accelerates deployment using existing configurations.',
        )


class UnnumberedDocumentTests(unittest.TestCase):
    def test_a_document_without_numbers_reads_as_before(self):
        pages = [(1, """BACKGROUND
The terminal stores crude oil in six tanks.
SCOPE OF WORK
The Contractor shall inspect the tank foundations.
DELIVERABLES
Inspection report""")]
        scope = read_scope(pages)
        self.assertEqual([h['subject'] for h in scope['headings']], ['background', 'work', 'deliverables'])
        self.assertIn('inspect the tank foundations', texts(scope, 'work'))


if __name__ == '__main__':
    unittest.main()
