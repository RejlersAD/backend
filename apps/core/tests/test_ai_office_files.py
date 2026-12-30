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


class EstimateModeTests(ChatFileTests):
    """Man-hour estimates: whole files, more effort, no silent change of model, and the file says how it was made."""
    ASK = 'Prepare the deliverable list with man-hours and save it in Excel'
    OPUS = {'provider': 'anthropic', 'model_id': 'claude-opus-5-5', 'label': 'Claude'}
    GEMINI = {'provider': 'gemini', 'model_id': 'gemini-3.8-flash', 'label': 'Gemini'}
    REPLY = {'answer': ESTIMATE, 'provider': 'claude', 'model': 'claude-opus-5-5', 'token_usage': {}, 'stopped': ''}

    def ask(self, question, effects, choice=None, **data):
        choice = choice or self.OPUS
        models = [self.OPUS, self.GEMINI]
        with patch('apps.core.ai_workspace_views.conversation_models', return_value=([*models, {'provider': 'auto', 'model_id': 'auto'}], models, False)), \
                patch('apps.core.ai_workspace_views.resolve_provider_credential', return_value=('synthetic', {})), \
                patch('apps.core.ai_workspace_views.get_provider_configuration', return_value={'ready': True}), \
                patch('apps.pid_checker_v2.services.radai_chat.answer_question', side_effect=effects) as call:
            response = self.client.post(f'{self.base}send/', {'question': question, 'request_id': str(uuid4()),
                'provider': choice['provider'], 'model': choice['model_id'], **data}, format='json')
        return response, call

    def attach(self, size=0):
        text = 'SOW 8.4 firewater console. ' + 'word ' * (size // 5)
        response = self.client.post(f'{self.base}attachments/', {'file': SimpleUploadedFile('sow.txt', text.encode())}, format='multipart')
        self.assertEqual(response.status_code, 201, response.data)
        return response.data['id']

    def test_whole_file_method_and_effort(self):
        pk = self.attach(150000)  # well over the old 60,000 character limit
        response, call = self.ask(self.ASK, [self.REPLY], attachment_ids=[pk])
        self.assertEqual(response.status_code, 200, response.data)
        sent = call.call_args.kwargs
        self.assertGreater(len(sent['documents']), 150000)
        self.assertTrue(sent['cache_documents'])
        self.assertEqual(sent['context']['document_excerpt'], '')
        self.assertEqual((sent['effort'], sent['answer_tokens']), ('high', 64000))
        self.assertIn('ACTIVE SKILL: Man-hour estimate', sent['skill_prompt'])
        message = response.data['conversation']['messages'][-1]
        self.assertEqual(message['token_usage']['mode'], 'estimate')
        coverage = message['sources'][0]['coverage']
        self.assertFalse(coverage['partial'])
        self.assertEqual(coverage['selected_pages'], coverage['total_pages'])
        # The workbook says who wrote it and what was read.
        reply = self.client.get(f"{self.base}messages/{message['id']}/file/", {'type': 'xlsx'})
        notes = load_workbook(io.BytesIO(b''.join(reply.streaming_content)))['Notes']
        text = '\n'.join(str(row[0]) for row in notes.values)
        self.assertIn('Written by AI model: claude-opus-5-5', text)
        self.assertIn('all extracted text was read', text)
        # A follow-up keeps the method at normal effort; so does the file.
        _, call = self.ask('Now add telecom', [self.REPLY])
        self.assertIn('Man-hour estimate', call.call_args.kwargs['skill_prompt'])
        self.assertEqual(call.call_args.kwargs['effort'], '')
        self.assertEqual(call.call_args.kwargs['documents'], sent['documents'])

    def test_too_large_is_partial_and_says_so(self):
        pk = self.attach(600000)
        with self.settings(RADAI_CLAUDE_ATTACHED_CHARS=400000):
            response, call = self.ask(self.ASK, [self.REPLY], attachment_ids=[pk])
        self.assertLess(len(call.call_args.kwargs['documents']), 420000)
        self.assertFalse(call.call_args.kwargs['cache_documents'])
        self.assertIn('State that analysis is partial', call.call_args.kwargs['context']['notes'])
        self.assertTrue(response.data['conversation']['messages'][-1]['sources'][0]['coverage']['partial'])

    def test_chosen_model_is_not_swapped_for_an_estimate(self):
        pk = self.attach()
        response, call = self.ask(self.ASK, RuntimeError('down'), attachment_ids=[pk])
        self.assertEqual((response.status_code, call.call_count), (502, 1))
        self.assertIn('RADAI did not switch to another model', str(response.data['detail']))
        self.assertEqual(self.row.messages.count(), 0)
        gemini = {**self.REPLY, 'provider': 'gemini', 'model': 'gemini-3.8-flash'}
        response, call = self.ask(self.ASK, [RuntimeError('down'), gemini], {'provider': 'auto', 'model_id': 'auto'}, attachment_ids=[pk])
        self.assertEqual((response.status_code, call.call_count), (200, 2))  # Auto may switch, and the answer says so
        self.assertEqual(call.call_args.kwargs['documents'], '')
        self.assertIn('firewater console', call.call_args.kwargs['context']['document_excerpt'])

    def test_general_chat_estimates_use_opus_instead_of_the_low_cost_default(self):
        flash, other = self.GEMINI, {'provider': 'gemini', 'model_id': 'gemini-4-neon', 'label': 'Gemini'}
        offered = [flash, other, self.OPUS]
        pk = self.attach()
        def ask(question, effects, choice, menu=offered, **data):
            with patch('apps.core.ai_workspace_views.conversation_models', return_value=(menu, [flash], False)), \
                    patch('apps.core.ai_workspace_views.resolve_provider_credential', return_value=('synthetic', {})), \
                    patch('apps.core.ai_workspace_views.get_provider_configuration', return_value={'ready': True}), \
                    patch('apps.pid_checker_v2.services.radai_chat.answer_question', side_effect=effects) as call:
                response = self.client.post(f'{self.base}send/', {'question': question, 'request_id': str(uuid4()),
                    'provider': choice['provider'], 'model': choice['model_id'], **data}, format='json')
            return response, [row.kwargs['model'] for row in call.call_args_list]
        reply = {**self.REPLY, 'provider': 'gemini', 'model': flash['model_id']}
        with self.settings(RADAI_FILES_USE_CLAUDE=False):
            self.assertEqual(ask('What is in section 8.4?', [reply], flash, attachment_ids=[pk])[1], [flash['model_id']])
        response, used = ask('What is in section 8.4?', [RuntimeError('down'), reply], flash, attachment_ids=[pk])
        self.assertEqual(used, ['claude-opus-5-5', flash['model_id']])  # an ordinary question may switch, and says so
        self.assertTrue(response.data['conversation']['messages'][-1]['token_usage']['fallback_from'])
        response, used = ask(self.ASK, RuntimeError('down'), flash, attachment_ids=[pk])
        self.assertEqual((response.status_code, used), (502, ['claude-opus-5-5']))  # never back to Gemini unannounced
        response, used = ask(self.ASK, [self.REPLY], flash, attachment_ids=[pk])
        self.assertEqual((response.status_code, used), (200, ['claude-opus-5-5']))
        self.assertEqual(response.data['conversation']['messages'][-1]['token_usage']['estimate_model'], 'claude-opus-5-5')
        self.assertEqual(ask('Now add telecom', [self.REPLY], flash)[1], ['claude-opus-5-5'])  # so does a follow-up
        self.assertEqual(ask(self.ASK, [reply], other)[1], [other['model_id']])  # a picked model is kept
        self.assertEqual(ask(self.ASK, [reply], flash, menu=[flash, other])[1], [flash['model_id']])  # Claude not set up
        sonnet = {'provider': 'anthropic', 'model_id': 'claude-sonnet-5-5', 'label': 'Claude'}
        self.assertEqual(ask(self.ASK, [self.REPLY], flash, menu=[flash, sonnet])[1], ['claude-opus-5-5'])  # short menu
        with patch('apps.enterprise.enforcement.filter_chat_models', return_value=([], True)):  # not approved
            self.assertEqual(ask(self.ASK, [reply], flash)[1], [flash['model_id']])

    def test_other_questions_are_unchanged(self):
        pk = self.attach()
        response, call = self.ask('What is in section 8.4?', [RuntimeError('down'), self.REPLY], attachment_ids=[pk])
        self.assertEqual((response.status_code, call.call_count), (200, 2))
        self.assertEqual((call.call_args.kwargs['skill_prompt'], call.call_args.kwargs['effort']), ('', ''))
        self.assertNotIn('mode', response.data['conversation']['messages'][-1]['token_usage'])

    @staticmethod
    def drawing(pages=1, text=True):
        import pymupdf
        document = pymupdf.open()
        document.new_page(width=595, height=842).insert_text((50, 80), 'Legend and notes' if text else '')
        for number in range(pages):
            sheet = document.new_page(width=2384, height=1684)
            sheet.draw_circle((400, 400), 14)
            if text:
                sheet.insert_text((390, 400), f'PT {number}', fontsize=6)
        return document.tobytes()

    def upload(self, name, data):
        return self.client.post(f'{self.base}attachments/', {'file': SimpleUploadedFile(name, data)}, format='multipart')

    def test_claude_gets_the_original_pdf_and_enlarged_drawings(self):
        pk = self.upload('pid.pdf', self.drawing()).data['id']
        response, call = self.ask('Extract all instrument symbols', [self.REPLY], attachment_ids=[pk])
        self.assertEqual(response.status_code, 200, response.data)
        sent = call.call_args.kwargs
        self.assertEqual([block['type'] for block in sent['document_blocks']], ['document', 'text'] + ['image'] * 6)
        self.assertEqual((sent['documents'], sent['effort'], sent['answer_tokens'], sent['general_chat']), ('', 'high', 64000, False))
        self.assertIn('symbols', sent['context']['notes'])
        source = response.data['conversation']['messages'][-1]['sources'][0]
        self.assertEqual((source['location'], source['viewed'], source['enlarged']), ('whole file', 2, 1))
        self.assertEqual(source['coverage'], {'selected_pages': 2, 'total_pages': 2, 'partial': False})
        again = self.ask('And the valves?', [self.REPLY])[1].call_args.kwargs  # identical, so the provider can reuse it
        self.assertEqual(again['document_blocks'], sent['document_blocks'])

    def test_refused_original_is_sent_as_text(self):
        pk = self.upload('pid.pdf', self.drawing()).data['id']
        refused = RuntimeError('invalid pdf')
        refused.status_code = 400
        response, call = self.ask('List the instruments', [refused, self.REPLY], attachment_ids=[pk])
        self.assertEqual((response.status_code, call.call_count), (200, 2), response.data)
        self.assertNotIn('document_blocks', call.call_args.kwargs)
        self.assertIn('Legend and notes', call.call_args.kwargs['documents'])

    def test_scans_and_pictures_are_read_by_claude_only(self):
        from PIL import Image
        scan = self.upload('scan.pdf', self.drawing(text=False))
        self.assertEqual(scan.status_code, 201, scan.data)
        out = io.BytesIO()
        Image.new('RGB', (5000, 3000), 'white').save(out, 'PNG')
        picture = self.upload('photo.png', out.getvalue())
        ids = [scan.data['id'], picture.data['id']]
        response, call = self.ask('Read the tags', [self.REPLY], attachment_ids=ids)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data['conversation']['messages'][-1]['sources']), 2)
        response, _ = self.ask('Read the tags', [self.REPLY], self.GEMINI, attachment_ids=ids)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Only Claude can read them', str(response.data))

    def test_limits_of_one_request_are_kept_and_reported(self):
        from apps.core.ai_visual_files import visual_files, visual_note
        data = self.drawing(4)
        files = [{'key': 'a', 'name': 'a.pdf', 'label': 'a.pdf', 'load': lambda: data}]
        with self.settings(RADAI_CLAUDE_FILE_TOKENS=45000):
            blocks, results = visual_files(files)
        self.assertEqual((results['a']['seen'], results['a']['drawings']), (5, 4))
        self.assertLess(results['a']['enlarged'], 4)
        self.assertIn('of 4 drawing sheets are enlarged', visual_note(results, {'a': 'a.pdf'}))
        with patch('apps.core.ai_visual_files.limits', return_value=(2, 750000, 80 << 20)):
            blocks, results = visual_files(files)
        self.assertEqual((results['a']['seen'], results['a']['read']), (2, 5))  # the rest as text
        self.assertIn('PT 3', blocks[-1]['text'])

    def test_request_to_claude(self):
        from apps.pid_checker_v2.services import radai_chat
        reply = SimpleNamespace(model='', stop_reason='end_turn', content=[SimpleNamespace(type='text', text='ok')],
                                usage=SimpleNamespace(input_tokens=1, output_tokens=1))
        def request(model):
            with patch('anthropic.Anthropic') as client:
                client.return_value.messages.create.return_value = reply
                radai_chat.answer_question(question='Hi', context={}, provider='claude', api_key='synthetic', model=model,
                                           history=[{'role': 'user', 'content': 'Before'}], documents='x' * 90000,
                                           cache_documents=True, effort='high', answer_tokens=32000)
            return client.return_value.messages.create.call_args.kwargs
        sent = request('claude-opus-5-5')
        self.assertEqual((sent['output_config'], sent['max_tokens']), ({'effort': 'high'}, 32000))
        block = sent['messages'][0]['content'][0]
        self.assertTrue(block['text'].endswith('x' * 90000))
        self.assertEqual(block['cache_control'], {'type': 'ephemeral'})
        self.assertEqual(sent['messages'][1]['content'], 'Before')
        self.assertNotIn('output_config', request('claude-haiku-4-5'))
        with patch('anthropic.Anthropic') as client:
            client.return_value.messages.create.return_value = reply
            radai_chat.answer_question(question='Hi', context={}, provider='claude', api_key='synthetic', model='claude-opus-5-5',
                                       documents='sheet', document_blocks=[{'type': 'document'}], cache_documents=True)
        blocks = client.return_value.messages.create.call_args.kwargs['messages'][0]['content']
        self.assertEqual([block['type'] for block in blocks], ['text', 'document', 'text'])
        self.assertIn('cache_control', blocks[-1])

    def test_waiting_lines_while_the_model_thinks(self):
        import json
        import time
        from apps.core import ai_workspace_views as views
        def slow(request, row, workspace=None, on_delta=None):
            time.sleep(0.3)
            on_delta('Hello')
            return SimpleNamespace(data={'ok': True})
        with patch.object(views, 'STREAM_WAIT_SECONDS', 0.1), patch.object(views, 'send_conversation', slow), \
                patch('django.db.connections.close_all'):
            response = views.stream_send_conversation(SimpleNamespace(user=self.user, data={}), self.row)
            kinds = [json.loads(line)['type'] for line in response.streaming_content]
        self.assertEqual(kinds[0], 'wait')
        self.assertEqual(kinds[-2:], ['delta', 'done'])
