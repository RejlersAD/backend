"""Analysis engine v2, Phase 1: document readers (synthetic fixtures only)."""
from io import BytesIO
import re

from django.test import SimpleTestCase

from apps.sales.analysis_engine.ingest import CHUNK_CHARS, read_document
from apps.sales.analysis_engine.ingest.email_chain import split_chain
from apps.sales.analysis_engine.ingest.spreadsheet import Sheet, Workbook, render_sheet, workbook_text
from apps.sales.analysis_engine.ingest.text import clean, split_chunks

from . import analysis_engine_fixtures as fx

HEADER_LINE = re.compile(r'(?im)^\s*(?:From|To|Sent|Cc|Subject)\s*:')


def read(data, name):
    return read_document(BytesIO(data), name, len(data))


class SpreadsheetReaderTests(SimpleTestCase):
    def test_questionnaire_rows_are_labelled_and_helper_sheets_skipped(self):
        result = read(fx.questionnaire_xlsx(), 'questionnaire.xlsx')
        self.assertEqual(result.diagnostic, '')
        self.assertEqual([location for location, _ in result.pieces], ['Sheet Questions'])
        text = result.pieces[0][1]
        self.assertIn('Item 1.1 · Question: Do you intend to submit a proposal? · Answer: [blank]', text)
        self.assertNotIn('drop-down', text)  # help row between the header and the first item
        self.assertNotRegex(text, r'Row \d+: A=')
        self.assertEqual(result.meta['skipped_sheets'], [{'sheet': 'Lists', 'reason': 'validation_list'},
                                                         {'sheet': 'Calc', 'reason': 'hidden'}])

    def test_drop_down_source_found_from_either_validation_form(self):
        for form in ('standard', 'extension'):
            with self.subTest(form=form):
                result = read(fx.questionnaire_xlsx(hidden_sheet=False, validation=form, wide_list=True),
                              'questionnaire.xlsx')
                self.assertEqual(result.meta['skipped_sheets'], [{'sheet': 'Lists', 'reason': 'validation_list'}])
                self.assertNotIn('structure_checked', result.meta)

    def test_wide_sheet_without_validation_is_content(self):
        result = read(fx.questionnaire_xlsx(hidden_sheet=False, validation='none', wide_list=True), 'q.xlsx')
        self.assertEqual([location for location, _ in result.pieces], ['Sheet Questions', 'Sheet Lists'])

    def test_list_sheet_is_recognised_by_shape_when_no_validation_is_recorded(self):
        # .xls files expose no validation records: the neutral model decides by shape.
        book = Workbook(sheets=[
            Sheet('Form', [['No.', 'Requirement', 'Response'], ['1', 'Provide a method statement', '']]),
            Sheet('DV', [['Yes'], ['No'], ['N/A']]),
            Sheet('Old', [['x']], hidden=True),
        ])
        pieces, skipped = workbook_text(book)
        self.assertEqual([location for location, _ in pieces], ['Sheet Form'])
        self.assertEqual([item['reason'] for item in skipped], ['validation_list', 'hidden'])
        self.assertEqual(pieces[0][1], 'Item 1 · Requirement: Provide a method statement · Response: [blank]')

    def test_plain_table_without_number_column(self):
        text = render_sheet(Sheet('Rates', [['Role', 'Rate'], ['Engineer', '100'], ['Inspector', '80']]))
        self.assertEqual(text, 'Role: Engineer · Rate: 100\nRole: Inspector · Rate: 80')


class PdfReaderTests(SimpleTestCase):
    def test_running_header_and_footer_removed_and_body_kept(self):
        result = read(fx.running_header_pdf(), 'scope.pdf')
        self.assertEqual(result.diagnostic, '')
        text = '\n'.join(piece for _, piece in result.pieces)
        self.assertNotIn('Scope of Work - Page', text)
        self.assertNotIn('Rev 2', text)
        self.assertIn('Report findings within ten working days 3.2', text)  # trailing clause number kept
        self.assertIn('quality assurance records', text.replace('\n', ' '))  # hyphenation repaired
        self.assertEqual(result.pieces[0][0], 'Page 1')

    def test_ruled_table_read_as_labelled_rows_and_not_repeated_in_page_text(self):
        result = read(fx.table_pdf(), 'rates.pdf')
        located = dict(result.pieces)
        self.assertEqual(located['Page 1, table 1'], 'Role: Engineer · Day rate: 100\nRole: Inspector · Day rate: 80')
        self.assertEqual(located['Page 1'], 'Schedule of rates for inspection personnel.')

    def test_short_document_keeps_its_first_line(self):
        result = read(fx.running_header_pdf(pages=2), 'scope.pdf')
        self.assertIn('Scope of Work - Page 1', result.pieces[0][1])


class EmailReaderTests(SimpleTestCase):
    def test_chain_headers_become_metadata_not_text(self):
        result = read(fx.forwarded_eml(), 'forward.eml')
        messages = result.meta['messages']
        self.assertEqual(len(messages), 2)
        self.assertEqual(messages[1]['from_address'], f'tenders@{fx.CLIENT_DOMAIN}')
        self.assertIn('November 16, 2026', messages[1]['sent'])
        self.assertTrue(messages[1]['subject'].startswith(fx.REFERENCE))
        bodies = [text for location, text in result.pieces if location.startswith('Message ')]
        self.assertEqual(len(bodies), 2)
        for body in bodies:
            self.assertIsNone(HEADER_LINE.search(body))
            self.assertNotIn('safelinks', body)
            self.assertNotIn('Learn why this is important', body)
            self.assertNotIn('Disclaimer', body)
            self.assertNotIn('+00 000 0000', body)  # signature block
        self.assertIn('Submission is due by 29.11.2026 at 10 PM GST.', bodies[1])
        self.assertIn('internal target is 25.11.2026', bodies[0])

    def test_attachment_is_read_and_located(self):
        result = read(fx.forwarded_eml(), 'forward.eml')
        locations = [location for location, _ in result.pieces]
        self.assertIn('Attachment questionnaire.xlsx › Sheet Questions', locations)
        self.assertEqual(result.meta['attachments'], [{'name': 'questionnaire.xlsx', 'diagnostic': ''}])
        self.assertEqual(result.diagnostic, '')

    def test_wrapped_recipients_and_blank_lines_between_headers(self):
        messages = split_chain(fx.FORWARDED_BODY)
        self.assertEqual(len(messages), 2)
        self.assertIn(f'proposals@{fx.BIDDER_DOMAIN}', messages[1].headers['to'])

    def test_reply_marker_starts_a_message(self):
        messages = split_chain('Thanks, noted.\n\nOn Mon, 16 Nov 2026 at 09:00, Desk <d@example.test> wrote:\n> Please confirm.')
        self.assertEqual([message.body for message in messages], ['Thanks, noted.', '> Please confirm.'])


class ArchiveAndWordTests(SimpleTestCase):
    def test_zip_members_read_and_unsafe_paths_ignored(self):
        result = read(fx.tender_zip(), 'pack.zip')
        names = [item['name'] for item in result.meta['attachments']]
        self.assertEqual(names, ['pack/scope.pdf', 'pack/terms.docx'])
        text = '\n'.join(piece for _, piece in result.pieces)
        self.assertNotIn('must not be read', text)
        self.assertTrue(any(location.startswith('Attachment scope.pdf › Page 1') for location, _ in result.pieces))

    def test_word_paragraphs_and_tables_in_order(self):
        result = read(fx.terms_docx(), 'terms.docx')
        text = result.pieces[0][1]
        self.assertLess(text.index('12.1 The Contractor'), text.index('13. Liquidated Damages'))
        self.assertIn('Item: Retention · Value: 5%', text)
        self.assertEqual(result.meta['tables'], 1)


class CoverageAndChunkTests(SimpleTestCase):
    def test_corrupt_and_unknown_files_are_coverage_results(self):
        self.assertEqual(read(b'not a pdf', 'broken.pdf').diagnostic, 'invalid_document')
        self.assertEqual(read(b'PK\x03\x04broken', 'broken.xlsx').diagnostic, 'invalid_document')
        self.assertEqual(read(b'data', 'file.xyz').diagnostic, 'unsupported_format')

    def test_chunks_split_on_lines_and_fit_location_column(self):
        text = '\n'.join(f'Line {index} ' + 'x' * 90 for index in range(400))
        chunks = split_chunks('L' * 200, text, CHUNK_CHARS)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(value) <= CHUNK_CHARS for _, value in chunks))
        self.assertTrue(all(value.startswith('Line ') for _, value in chunks))
        self.assertTrue(all(len(location) <= 120 for location, _ in chunks))

    def test_clean_keeps_tender_text(self):
        self.assertEqual(clean('Scope:\r\n  Inspect   pumps\x00\r\n\r\n\r\n\r\nEnd'), 'Scope:\n Inspect pumps\n\nEnd')
