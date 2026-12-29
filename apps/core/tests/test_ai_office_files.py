"""RADAI Intelligence and Office files: attachments are read in full, answers download as Excel, Word, PDF and CSV."""
import io
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from docx import Document
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from apps.core import ai_answer_files, ai_design
from apps.core.ai_workspace_models import AIWorkspaceAttachment, AIWorkspaceConversation, AIWorkspaceMessage
from apps.core.ai_workspace_views import ATTACHED_CHARS, attachment_evidence, saved_sources
from apps.core.intelligence_knowledge import MAX_PAGE_CHARS, extract_pages
from .test_ai_workspace_http import allow_full_intelligence, enable_local_model

ESTIMATE = '''## Man-hour estimate

| Deliverable | Qty | Hours each | Total hours |
|---|---|---|---|
| Instrument index | 2 | 40 | 80 |
| Cable schedule | 3 | 24.5 | 73.5 |
| Subtotal | | | 153.5 |
| Telecom layout | 4 | 30 | 125 |
| Total | | | 1,278.5 |

- Based on **17 weeks** of meetings [F11 p.2]
'''


def stored(data):
    return SimpleNamespace(open=lambda mode='rb': io.BytesIO(data))


def saved(document):
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()


class ExtractionTests(SimpleTestCase):
    def test_word_tables_and_order_are_kept(self):
        document = Document()
        document.sections[0].header.paragraphs[0].text = 'DOC-001 Rev B'
        document.add_heading('Scope', 1)
        document.add_paragraph('Before the table.')
        table = document.add_table(rows=2, cols=3)
        for index, text in enumerate(['Tag', 'Range', 'Service', 'PT-100', '', 'Fuel gas']):
            table.rows[index // 3].cells[index % 3].text = text
        document.add_paragraph('After the table.')
        _sha, pages, truncated = extract_pages(stored(saved(document)), 'spec.docx')
        text = pages[0]['text']
        self.assertFalse(truncated)
        self.assertIn('DOC-001 Rev B', text)
        self.assertIn('PT-100 |  | Fuel gas', text)  # the blank keeps its column
        self.assertLess(text.index('Before'), text.index('PT-100'))
        self.assertLess(text.index('PT-100'), text.index('After'))

    def test_word_file_with_only_a_table_is_readable(self):
        document = Document()
        document.add_table(rows=1, cols=1).rows[0].cells[0].text = 'Only in a table'
        self.assertIn('Only in a table', extract_pages(stored(saved(document)), 'a.docx')[1][0]['text'])

    def test_long_files_are_split_not_cut(self):
        book = Workbook()
        book.active.title = 'Index'
        book.active.append(['Tag', 'Service'])
        for number in range(1200):
            book.active.append([f'PT-{number:04d}', 'Fuel gas pressure'])
        _sha, pages, truncated = extract_pages(stored(saved(book)), 'index.xlsx')
        self.assertFalse(truncated)
        self.assertGreater(len(pages), 5)
        self.assertTrue(all(len(page['text']) <= MAX_PAGE_CHARS for page in pages))
        self.assertTrue(all(page['text'].startswith('1: Tag | Service') for page in pages))  # headings on every part
        everything = '\n'.join(page['text'] for page in pages)
        self.assertEqual(sum(f'PT-{number:04d}' in everything for number in range(1200)), 1200)
        long_line = extract_pages(stored(b'x' * 9000), 'a.txt')[1]
        self.assertEqual(sum(len(page['text']) for page in long_line), 9000)

    def test_blank_cells_and_uncalculated_formulas(self):
        book = Workbook()
        for row in (['Tag', 'Low', 'High'], ['PT-1', None, 10], ['Sum', None, '=SUM(C2:C2)']):
            book.active.append(row)
        text = extract_pages(stored(saved(book)), 'a.xlsm')[1][0]['text']
        self.assertIn('2: PT-1 |  | 10', text)
        self.assertIn('3: Sum |  | =SUM(C2:C2)', text)

    def test_powerpoint(self):
        from pptx import Presentation
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[1])
        slide.shapes.title.text = 'Kick-off'
        slide.placeholders[1].text = 'Schedule: 17 weeks'
        pages = extract_pages(stored(saved(deck)), 'a.pptx')[1]
        self.assertEqual(pages[0]['location'], 'slide 1')
        self.assertIn('17 weeks', pages[0]['text'])


class EvidenceTests(SimpleTestCase):
    def attachment(self, pages, pk=1):
        return SimpleNamespace(pk=pk, name=f'{pk}.docx', sha256='a', file=None, extracted_pages=pages)

    def setUp(self):
        digest = patch('apps.core.ai_workspace_views.compute_sha256', return_value='a')
        digest.start()
        self.addCleanup(digest.stop)

    def test_a_file_that_fits_is_given_whole(self):
        pages = [{'location': f'document (part {n} of 10)', 'text': f'{n} ' + 'x' * 3000} for n in range(1, 11)]
        rows = attachment_evidence([self.attachment(pages)], 'nothing in common', ATTACHED_CHARS['anthropic'])
        self.assertEqual([len(row['excerpt']) for row in rows], [len(page['text']) for page in pages])
        self.assertEqual([row['location'] for row in saved_sources(rows, [self.attachment(pages)])], ['whole file'])

    def test_a_large_file_gives_its_opening_and_the_best_parts(self):
        pages = [{'location': f'page {n}', 'text': ('valve ' if n == 77 else 'other ') * 600} for n in range(1, 101)]
        rows = attachment_evidence([self.attachment(pages)], 'Which valve is used?', 12000)
        self.assertIn('page 1', [row['location'] for row in rows])
        self.assertIn('page 77', [row['location'] for row in rows])
        self.assertLessEqual(sum(len(row['excerpt']) for row in rows), 12000)

    def test_page_number_question_on_a_word_file_still_reads_it(self):
        rows = attachment_evidence([self.attachment([{'location': 'document', 'text': 'Scope'}])], 'Fix page 3', 12000)
        self.assertEqual(len(rows), 1)


class WorkbookTests(SimpleTestCase):
    def build(self, text, **options):
        data = ai_answer_files.build_file('xlsx', 'Estimate.xlsx', text, **options)
        return load_workbook(io.BytesIO(data)), load_workbook(io.BytesIO(data), data_only=True)

    def test_numbers_checked_formulas_and_totals(self):
        book, values = self.build(ESTIMATE, formulas={'Total hours': '[Qty]*[Hours each]'})
        self.assertEqual(book.sheetnames, ['Man-hour estimate', 'Notes'])
        sheet, shown = book.worksheets[0], values.worksheets[0]
        self.assertEqual([cell.value for cell in sheet[4]], ['Deliverable', 'Qty', 'Hours each', 'Total hours'])
        self.assertEqual(sheet['D5'].value, '=(B5*C5)')
        self.assertEqual(shown['D6'].value, 73.5)  # shown before Excel recalculates (protected view, previews)
        self.assertEqual(sheet['D7'].value, '=SUM(D5:D6)')
        # 4 x 30 is 120, not 125: the answer's number stays, highlighted, with the calculated value in a comment.
        self.assertEqual(sheet['D8'].value, 125)
        self.assertIn('gives 120', sheet['D8'].comment.text)
        self.assertEqual(sheet['D9'].value, 1278.5)
        self.assertIn('278.5', sheet['D9'].comment.text)
        self.assertIn('2 highlighted values', book['Notes']['A4'].value)

    def test_grand_total_over_subtotals(self):
        book, _ = self.build('| A | h |\n|---|---|\n| x | 1 |\n| y | 2 |\n| Subtotal | 3 |\n| z | 4 |\n| Subtotal | 4 |\n| Grand total | 7 |')
        sheet = book.worksheets[0]
        self.assertEqual(sheet['B7'].value, '=SUM(B5:B6)')
        self.assertEqual(sheet['B10'].value, '=SUM(B5:B6,B8:B8)')

    def test_text_stays_text(self):
        text = ('| Tag | Value |\n|---|---|\n| 007 | =WEBSERVICE("http://x.test") |\n| 6"-P\\|1 | =1+1 |')
        book, _ = self.build(text, formulas={'Value': '__import__("os")', 'Tag': '[Value]**9'})
        sheet = book.worksheets[0]
        self.assertEqual(sheet['A5'].value, '007')
        self.assertEqual(sheet['A6'].value, '6"-P|1')
        for cell in ('B5', 'B6'):
            self.assertEqual(sheet[cell].data_type, 's')

    def test_csv_from_an_older_answer_becomes_a_sheet(self):
        text = 'Copy this:\n\n```csv\nClusters,4\nItem,Hours\nA,"=B1*10"\nB,=HYPERLINK("http://x.test")\n```'
        book, _ = self.build(text)
        sheet = book.worksheets[0]
        self.assertEqual((sheet['B1'].value, sheet['B3'].value), (4, '=B1*10'))
        self.assertEqual(sheet['B4'].data_type, 's')

    def test_word_pdf_csv_and_plain_design(self):
        for design in ('rejlers', 'plain'):
            document = Document(io.BytesIO(ai_answer_files.build_file('docx', 'a.docx', ESTIMATE, design=design)))
            self.assertEqual(document.tables[0].rows[1].cells[0].text, 'Instrument index')
            self.assertTrue(ai_answer_files.build_file('pdf', 'a.pdf', ESTIMATE, design=design).startswith(b'%PDF'))
        text = ai_answer_files.build_file('csv', 'a.csv', '| A | B |\n|---|---|\n| =1+1 | -5 |').decode('utf-8-sig')
        self.assertEqual(text, "A,B\r\n'=1+1,-5\r\n")

    def test_file_names(self):
        self.assertEqual(ai_answer_files.file_name('../Est: Rev A.xlsx', '', 'xlsx'), 'Est Rev A.xlsx')
        self.assertEqual(ai_answer_files.file_name('', 'Chat title', 'docx'), 'Chat title.docx')

    def test_cut_off_answer_is_marked(self):
        book, _ = self.build(ESTIMATE, warnings=[ai_answer_files.CUT_OFF_WARNING])
        self.assertIn('length limit', ' '.join(str(cell.value) for cell in book['Notes']['A']))
        self.assertEqual(ai_design.parse_blocks('---\ntext'), [('para', 'text')])


class ChatFileTests(TestCase):
    def setUp(self):
        allow_full_intelligence(self)
        enable_local_model()
        import tempfile
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        storage = AIWorkspaceAttachment._meta.get_field('file').storage
        old = storage._location
        storage._location = folder.name
        self.addCleanup(setattr, storage, '_location', old)
        users = get_user_model().objects
        self.user = users.create_user(username='office', email='office@example.test')
        self.other = users.create_user(username='office2', email='office2@example.test')
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        self.row = AIWorkspaceConversation.objects.create(owner=self.user, title='Trail estimate')
        self.base = f'/api/v1/ai-workspaces/general/conversations/{self.row.pk}/'

    def answer(self, content, **extra):
        return AIWorkspaceMessage.objects.create(conversation=self.row, role='assistant', content=content, **extra)

    def file(self, message, **query):
        return self.client.get(f'{self.base}messages/{message.pk}/file/', query)

    def test_download_and_previous_answer(self):
        self.answer(ESTIMATE)
        message = self.answer('Here is the file.\n```radai_file\n{"format":"xlsx","name":"Sanu estimate","content":"previous",'
                              '"formulas":{"Total hours":"[Qty]*[Hours each]"}}\n```')
        response = self.file(message, type='xlsx')
        self.assertEqual(response.status_code, 200)
        self.assertIn('Sanu estimate.xlsx', response['Content-Disposition'])
        book = load_workbook(io.BytesIO(b''.join(response.streaming_content)))
        self.assertEqual(book.worksheets[0]['D5'].value, '=(B5*C5)')
        for kind in ('docx', 'pdf', 'csv'):
            self.assertEqual(self.file(message, type=kind).status_code, 200)
        self.assertEqual(self.file(message, type='exe').status_code, 400)

    def test_only_people_who_can_read_the_chat(self):
        message = self.answer(ESTIMATE)
        stranger = APIClient()
        stranger.force_authenticate(self.other)
        self.assertEqual(stranger.get(f'{self.base}messages/{message.pk}/file/').status_code, 404)
        self.assertEqual(APIClient().get(f'{self.base}messages/{message.pk}/file/').status_code, 401)

    def test_create_file_works_in_a_project(self):
        project = self.client.post('/api/v1/ai-workspaces/', {'name': 'P'}, format='json').data['id']
        base = f'/api/v1/ai-workspaces/{project}/conversations/'
        chat = self.client.post(base, {}, format='json').data['id']
        made = self.client.post(f'{base}{chat}/documents/', {'content': ESTIMATE, 'format': 'xlsx', 'filename': 'a'}, format='json')
        self.assertEqual(made.status_code, 201, made.data)
        self.assertEqual(self.client.get(f'{base}{chat}/documents/{made.data["id"]}/download/').status_code, 200)

    def upload(self, name, data):
        return self.client.post(f'{self.base}attachments/', {'file': SimpleUploadedFile(name, data)}, format='multipart')

    def send(self, **data):
        with patch('apps.pid_checker_v2.services.radai_chat.answer_question', return_value={
                'answer': 'ok', 'provider': 'ollama', 'model': 'qwen3:8b', 'token_usage': {}, 'stopped': 'answer_limit'}) as model:
            response = self.client.post(f'{self.base}send/', {'question': 'Check it', 'request_id': str(uuid4()), **data}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        return response, model.call_args.kwargs

    def test_unreadable_formats_say_what_to_do(self):
        self.assertIn('Save As', str(self.upload('a.xls', b'\xd0\xcf\x11\xe0').data))
        self.assertIn('protected', str(self.upload('a.xlsx', b'\xd0\xcf\x11\xe0 data').data))

    def test_earlier_files_stay_and_the_model_knows_it_can_make_files(self):
        first = self.upload('a.txt', b'First file: alpha').data['id']
        second = self.upload('b.txt', b'Second file: beta').data['id']
        _, sent = self.send(attachment_ids=[first])
        self.assertIn('Never say that you cannot create or save a file', sent['extra_rules'])
        response, sent = self.send(attachment_ids=[second])
        self.assertIn('alpha', sent['context']['document_excerpt'])
        self.assertIn('beta', sent['context']['document_excerpt'])
        messages = response.data['conversation']['messages']
        self.assertEqual([[ref['id'] for ref in row['attachments']] for row in messages if row['role'] == 'user'], [[first], [second]])
        self.assertEqual(messages[-1]['token_usage']['stopped'], 'answer_limit')
