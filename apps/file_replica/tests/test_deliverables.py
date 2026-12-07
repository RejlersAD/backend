"""Any deliverable of a project drafted from its own files (no real AI call: `deliverables.ask` is replaced)."""
import io
import json
from unittest.mock import patch

import pymupdf
from django.test import SimpleTestCase, override_settings
from openpyxl import Workbook, load_workbook

from apps.file_replica import clouds, deliverables, managed
from apps.file_replica.models import ReplicaJob
from apps.file_replica.tests.test_managed import BASE, ManagedFilesBase, pid_pdf

PIDS, EQUIPMENT = '5. Engineering/5.1 Process/PRO-006 P&IDs', '5. Engineering/5.1 Process/PRO-009 Equipment List'


class DeliverableRulesTests(SimpleTestCase):
    def test_every_standard_deliverable_has_a_sensible_mode(self):
        from apps.core.ai_engineering_standard import deliverables as standard
        modes = {row['doc_id']: deliverables.spec(row['doc_id'], row['title'])['mode'] for row in standard()}
        for doc_id in ('PRO-008', 'PRO-009', 'INS-007', 'INS-008', 'INS-016', 'PIP-010', 'ELE-005', 'ELE-019', 'MEC-007', 'PIP-027'):
            self.assertEqual(modes[doc_id], 'table', doc_id)
        for doc_id in ('PRO-001', 'PRO-005', 'MEC-003', 'COR-001', 'HSE-001', 'PIP-003'):
            self.assertEqual(modes[doc_id], 'document', doc_id)
        for doc_id in ('PRO-006', 'PRO-003', 'PIP-006', 'PIP-020', 'PIP-021', 'ELE-013', 'CIV-010', 'PRO-011'):
            self.assertEqual(modes[doc_id], 'drawing', doc_id)

    def test_answers_cut_short_or_wrapped_still_count(self):
        self.assertEqual(deliverables.json_objects('```json\n[{"Tag": "V-1"}, {"Tag": "V-2"}, {"Tag": "V'), [{'Tag': 'V-1'}, {'Tag': 'V-2'}])
        self.assertEqual(deliverables.json_objects('{"rows": [{"Tag": "V-1"}]}'), [{'Tag': 'V-1'}])
        self.assertEqual(deliverables.json_objects('[]'), [])


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class DeliverableJobBase(ManagedFilesBase):
    def setUp(self):
        super().setUp()
        self.scope = managed.project_scope(self.make_project(code='5901234', name='Sample'))
        self.root = self.scope.relative_path
        for folder in (PIDS, EQUIPMENT, '5. Engineering/5.1 Process/PRO-001 Process Design Basis',
                       '5. Engineering/5.1 Process/PRO-016 Relief Load Schedule', '5. Engineering/5.3 Piping/PIP-020 Piping Isometrics'):
            managed.ensure_folder(self.scope, f'{self.root}/{folder}')
        for target in ('apps.ai_budget.hooks.dedicated_keys', ):
            mock = patch(target, return_value={})
            mock.start()
            self.addCleanup(mock.stop)
        self.owner_client = self.client_for(self.owner)
        self.calls = []

    def put(self, path, data):
        return managed.put_file(self.scope, f'{self.root}/{path}', data)[0]

    def start(self, answers, client=None, **params):
        queue = list(answers)

        def fake(provider, model, prompt, images=()):
            self.calls.append((provider, model, prompt, len(images)))
            answer = queue.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return (answer if isinstance(answer, str) else json.dumps(answer)), 10, 5, False
        with patch('apps.file_replica.deliverables.ask', side_effect=fake):
            return (client or self.owner_client).post(BASE + 'jobs/', {'scope': str(self.scope.pk), 'kind': 'deliverable', 'params': params}, format='json')

    def book(self, name):
        return load_workbook(io.BytesIO(managed.read_bytes(managed.get_entry(self.scope, f'{self.root}/{name}'))))


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class DeliverableJobTests(DeliverableJobBase):
    def test_equipment_list_from_pids(self):
        self.put(f'{PIDS}/A-0021.pdf', pid_pdf('V-803-TF'))
        self.put(f'{PIDS}/A-0022.pdf', pid_pdf('NOTES'))
        started = self.start([
            [{'Tag': 'V-803-TF', 'Equipment name / Service': 'Slug catcher', 'Design pressure': '10 barg', 'where': 'C-4', 'confidence': 'high'},
             {'Tag': 'P-801A', 'Remarks': '=HYPERLINK("http://x")', 'confidence': 'low'}],
            [{'Tag': 'V-803-TF', 'Design pressure': '12 barg', 'Material': 'CS', 'confidence': 'high'}]], doc_id='PRO-009')
        self.assertEqual(started.status_code, 201, started.data)
        job = ReplicaJob.objects.get(pk=started.data['id'])
        self.assertEqual((job.status, job.result['revision'], job.result['lines']), ('completed', 'A', 2), job.error)
        self.assertEqual([call[3] for call in self.calls], [7, 7])  # whole sheet + 6 enlarged parts, one call per sheet
        book = self.book(f'{EQUIPMENT}/5901234-PRO-009-A_Equipment List (DRAFT).xlsx')
        head, *rows = list(book['Equipment List'].iter_rows())
        rows = {row[1].value: {h.value: c for h, c in zip(head, row)} for row in rows}
        vessel = {name: cell.value for name, cell in rows['V-803-TF'].items()}
        self.assertEqual((vessel['Design pressure'], vessel['Material'], vessel['Verify']), ('10 barg', 'CS', 'Confirmed twice'))
        self.assertIn('A-0021.pdf sh. 1 (C-4); A-0022.pdf sh. 1', vessel['Source'])
        self.assertEqual((rows['P-801A']['Verify'].value, rows['P-801A']['Remarks'].data_type), ('Verify (unclear)', 's'))  # never a formula
        self.assertIn('12 barg', [row[1] for row in book['Findings'].iter_rows(values_only=True)][1])
        # The next run is revision B and archives A; only the named file is read.
        self.calls.clear()
        self.start([[{'Tag': 'V-1', 'confidence': 'high'}]], doc_id='pro-009', sources=['A-0022.pdf'], focus='vessels only')
        self.assertEqual(len(self.calls), 1)
        self.assertIn('vessels only', self.calls[0][2])
        self.assertIsNotNone(managed.get_entry(self.scope, f'{self.root}/{EQUIPMENT}/5901234-PRO-009-B_Equipment List (DRAFT).xlsx'))
        self.assertIsNotNone(managed.get_entry(self.scope, f'{self.root}/9. Archive/5901234-PRO-009-A_Equipment List (DRAFT).xlsx'))

    def test_a_folder_added_by_the_team_is_a_deliverable(self):
        self.put('4. Client Input Data/relief.txt', b'PSV-101 blocked outlet 1200 kg/h')
        self.put('4. Client Input Data/legend.txt', b'PSV = pressure safety valve')
        started = self.start([[{'PSV': 'PSV-101', 'Load': '1200 kg/h', 'confidence': 'high'}]], doc_id='PRO-016',
                             sources=['4. Client Input Data/relief.txt'], legend=['legend.txt'], columns=['PSV', 'Load'])
        self.assertEqual(started.data['status'], 'completed', started.data)
        self.assertIn('pressure safety valve', self.calls[0][2])
        book = self.book('5. Engineering/5.1 Process/PRO-016 Relief Load Schedule/5901234-PRO-016-A_Relief Load Schedule (DRAFT).xlsx')
        self.assertEqual([c.value for c in book.worksheets[0][2]][1:3], ['PSV-101', '1200 kg/h'])

    def test_document_deliverable_is_a_word_draft(self):
        import docx
        self.put('4. Client Input Data/BOD.txt', b'Design life 25 years')
        started = self.start([[{'heading': 'General', 'text': 'Design life 25 years [BOD.txt]\n- Feed: TBC'}, {'open_items': ['Feed composition: client']}]],
                             doc_id='PRO-001', sources=['BOD.txt'])
        self.assertEqual((started.data['status'], started.data['result']['unit']), ('completed', 'section'), started.data)
        path = f'{self.root}/5. Engineering/5.1 Process/PRO-001 Process Design Basis/5901234-PRO-001-A_Process Design Basis (DRAFT).docx'
        text = '\n'.join(p.text for p in docx.Document(io.BytesIO(managed.read_bytes(managed.get_entry(self.scope, path)))).paragraphs)
        for part in ('DRAFT', 'Design life 25 years [BOD.txt]', 'Feed composition: client'):
            self.assertIn(part, text)

    def test_refused_or_failed_runs_save_nothing(self):
        for params in ({'doc_id': 'PRO-009'}, {'doc_id': 'PRO-999'}, {'doc_id': 'PIP-020'}, {}, {'doc_id': 'PRO-009', 'sources': ['nope.pdf']},
                       {'doc_id': 'PRO-009', 'columns': 'Tag'}):
            self.assertEqual(self.start([], **params).status_code, 400, params)  # no files, no folder, a drawing...
        self.put(f'{PIDS}/A.pdf', pid_pdf('V-1'))
        self.assertEqual(self.start([], client=self.client_for(self.outsider), doc_id='PRO-009').status_code, 404)
        with override_settings(FILE_REPLICA_MEMBER_ACCESS='viewer'):
            self.assertEqual(self.start([], doc_id='PRO-009').status_code, 403)
        empty = self.start([[{'sheet': 'A', 'seen': 'none'}], []], doc_id='PRO-009').data  # an empty sheet is read twice
        self.assertEqual((empty['status'], len(self.calls)), ('failed', 2))
        self.assertIn('nothing found on sh. 1 (read twice)', empty['error'])
        failed = self.start([RuntimeError('a'), RuntimeError('b'), RuntimeError('c')], doc_id='PRO-009').data  # Auto: every provider tried
        self.assertEqual(failed['status'], 'failed')
        self.assertIn('could not read it', failed['error'])
        menu = ([{'provider': 'anthropic', 'model_id': 'claude-x', 'label': 'X'}], [], False)
        self.calls.clear()
        with patch('apps.core.ai_workspace_views.conversation_models', return_value=menu):
            self.start([RuntimeError('limit')], doc_id='PRO-009', model={'provider': 'anthropic', 'model_id': 'claude-x'})
        self.assertEqual([call[:2] for call in self.calls], [('claude', 'claude-x')])  # no other paid model instead
        self.assertFalse(deliverables._files_below(self.scope, EQUIPMENT))

    def test_chat_attachment_is_filed_with_the_pids_and_read(self):
        import hashlib
        from django.core.files.base import ContentFile
        from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceAttachment, AIWorkspaceConversation
        workspace = AIWorkspace.objects.create(name='AI', owner=self.owner, enterprise_project=self.scope.project)
        conversation = AIWorkspaceConversation.objects.create(workspace=workspace, owner=self.owner, title='Chat')
        data = pid_pdf('V-9')
        attachment = AIWorkspaceAttachment(conversation=conversation, user=self.owner, name='Mine.pdf', size=len(data),
                                           content_type='application/pdf', sha256=hashlib.sha256(data).hexdigest())
        attachment.file.save('mine.pdf', ContentFile(data), save=False)
        attachment.save()
        self.addCleanup(attachment.file.storage.delete, attachment.file.name)
        body = {'scope': str(self.scope.pk), 'kind': 'deliverable', 'params': {'doc_id': 'PRO-009', 'attachments': ['Mine.pdf']},
                'origin': {'ai_workspace': workspace.pk, 'conversation': conversation.pk}}
        with patch('apps.file_replica.deliverables.ask', return_value=('[{"Tag": "V-9", "confidence": "high"}]', 1, 1, False)):
            started = self.owner_client.post(BASE + 'jobs/', body, format='json')
        self.assertEqual((started.data['status'], started.data['params']['sources']), ('completed', [f'{PIDS}/Mine.pdf']), started.data)
        body['params']['attachments'] = ['other.pdf']
        self.assertEqual(self.owner_client.post(BASE + 'jobs/', body, format='json').status_code, 400)

    def test_plan_and_chat_rules_follow_the_project_folders(self):
        from apps.core.ai_project_files import project_file_context
        from apps.core.ai_workspace_models import AIWorkspace
        self.put(f'{PIDS}/A.pdf', pid_pdf('V-1'))
        plan = self.owner_client.get(BASE + 'jobs/plan/', {'scope': str(self.scope.pk), 'doc_id': 'PRO-009'})
        self.assertEqual((plan.data['title'], plan.data['sources'], plan.data['folder']), ('Equipment List', ['A.pdf'], EQUIPMENT))
        self.assertEqual(self.client_for(self.outsider).get(BASE + 'jobs/plan/', {'scope': str(self.scope.pk), 'doc_id': 'PRO-009'}).status_code, 404)
        workspace = AIWorkspace.objects.create(name='AI', owner=self.owner, enterprise_project=self.scope.project)
        context = project_file_context(self.owner, workspace, 'Extract the Equipment List from P&ID')
        self.assertIn('PRO-009 Equipment List', context['cache_prefix'])
        self.assertIn('PRO-016 Relief Load Schedule', context['cache_prefix'])
        self.assertNotIn('PIP-020', context['cache_prefix'])
        self.assertIn('"op": "deliverable"', context['domain_prompt'])

    def test_line_list_request_uses_the_line_list_builder_in_a_renamed_folder(self):
        managed.rename(managed.get_entry(self.scope, f'{self.root}/{PIDS}'), 'PRO-006 P&ID drawings')
        self.put('5. Engineering/5.1 Process/PRO-006 P&ID drawings/A.pdf', pid_pdf('10"-SG-AC3N-8133'))
        with patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=RuntimeError('no key')):
            started = self.start([], doc_id='PRO-010')
        self.assertEqual((started.data['kind'], started.data['status'], started.data['result']['lines']), ('line_list', 'completed', 1), started.data)


def cloud(page, x0, y0, x1, y1, colour):
    """A closed chain of 20 pt arcs bulging outwards."""
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for (ax, ay), (bx, by) in zip(corners, corners[1:]):
        steps = max(1, round((abs(bx - ax) + abs(by - ay)) / 20))
        step = pymupdf.Point((bx - ax) / steps, (by - ay) / steps)
        out = pymupdf.Point(step.y * .4, -step.x * .4)
        for i in range(steps):
            a = pymupdf.Point(ax, ay) + step * i
            page.draw_bezier(a, a + step * .2 + out, a + step * .8 + out, a + step, color=colour)


def cloud_pdf(legend=('SCOPE CLOUD', 'REVISION CLOUD'), sheets=2):
    """Sheet 1: V-1 in a red cloud, V-2 in a blue one, V-3 in neither. Sheet 2: V-4, no cloud."""
    red, blue = (1, 0, 0), (0, 0, 1)
    doc = pymupdf.open()
    for number in range(sheets):
        page = doc.new_page(width=1200, height=800)
        for i in range(60):
            page.draw_line((50 + i, 700), (50 + i, 705))
        for (y, colour), text in zip(((500, red), (600, blue)), legend):
            cloud(page, 1000, y, 1060, y + 20, colour)
            page.insert_text((1080, y + 14), text, fontsize=8)
        if number == 0:
            cloud(page, 100, 100, 300, 200, red)
            cloud(page, 400, 100, 600, 200, blue)
            for x, text in ((180, 'V-1001'), (480, 'V-1002'), (750, 'V-1003')):
                page.insert_text((x, 150), text)
            page.insert_text((120, 180), '10"-SG-AC3N-8133')
            page.insert_text((700, 300), '12"-SG-AC3N-8134')
        else:
            page.insert_text((180, 150), 'V-1004')
    return doc.tobytes()


ROWS = [[{'Tag': 'V-1001', 'Material': 'CS', 'confidence': 'high'}, {'Tag': 'V-1002', 'confidence': 'high'},
         {'Tag': 'V-1003', 'confidence': 'high'}, {'Tag': 'V-9', 'cloud': 'out', 'confidence': 'high'}],
        [{'Tag': 'V-1004', 'confidence': 'high'}]]


class CloudRulesTests(SimpleTestCase):
    def test_the_legend_of_the_drawing_says_what_a_colour_means(self):
        with pymupdf.open(stream=cloud_pdf(('- REVISION CLOUD', 'HOLD CLOUD'))) as doc:
            found = clouds.FileClouds(doc)
            self.assertEqual((found.meaning, found.notes), ({'red': 'revision', 'blue': 'hold'}, []))
            sheet = found.sheet(1)
            self.assertEqual([sheet.inside(tag) for tag in ('V-1001', 'V-1002', 'V-1003', 'V-7')], [{'revision'}, {'hold'}, set(), None])
            self.assertTrue(found.sheet(2).skip('hold'))
            self.assertFalse(found.sheet(2).skip('scope'))
        with pymupdf.open(stream=cloud_pdf(())) as doc:  # no legend: assumed from the colours, and said so
            found = clouds.FileClouds(doc)
            self.assertEqual((found.meaning, len(found.notes)), ({'red': 'scope', 'blue': 'revision'}, 2))


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class CloudJobTests(DeliverableJobBase):
    def tags(self, book, sheet):
        head, *rows = book[sheet].iter_rows(values_only=True) if sheet in book.sheetnames else [()]
        return {row[1]: dict(zip(head, row)) for row in rows}

    def run_list(self, **params):
        self.calls.clear()
        started = self.start(ROWS, doc_id='PRO-009', **params)
        self.assertEqual(started.data['status'], 'completed', started.data)
        return started.data['result'], load_workbook(io.BytesIO(managed.read_bytes(managed.get_entry(self.scope, started.data['result']['files'][0]['path']))))

    def test_cloud_choice_on_a_list(self):
        self.put(f'{PIDS}/A.pdf', cloud_pdf())
        _result, book = self.run_list()
        self.assertEqual({tag: row['Cloud'] for tag, row in self.tags(book, 'Equipment List').items()},
                         {'V-1001': 'Scope', 'V-1002': 'Revision', 'V-1003': 'Outside', 'V-1004': 'Outside', 'V-9': 'Not located: check'})
        result, book = self.run_list(clouds='scope')  # a sheet without a scope cloud counts as all new scope
        self.assertEqual((set(self.tags(book, 'Equipment List')), result['outside']), ({'V-1001', 'V-1004'}, 3))
        self.assertEqual(set(self.tags(book, 'Outside clouds')), {'V-1002', 'V-1003', 'V-9'})
        self.assertIn('shaded', self.calls[0][2])
        result, book = self.run_list(clouds='revision')  # sheet 2 has no revision cloud: not sent to the AI
        self.assertEqual((set(self.tags(book, 'Equipment List')), len(self.calls)), ({'V-1002'}, 1))
        self.assertEqual(self.start([], doc_id='PRO-009', clouds='green').status_code, 400)

    def test_check_an_existing_list_against_the_drawings(self):
        self.put(f'{PIDS}/A.pdf', cloud_pdf())
        self.assertEqual(self.start(ROWS, doc_id='PRO-009', check=True).status_code, 400)  # no list yet
        book = Workbook()
        for row in (['Our equipment list'], [], ['Tag', 'Material'], ['V-1001', 'SS'], ['V-1003', 'CS'], ['V-5000', 'CS']):
            book.active.append(row)
        out = io.BytesIO()
        book.save(out)
        entry = self.put(f'{EQUIPMENT}/Ours.xlsx', out.getvalue())
        plan = self.owner_client.get(BASE + 'jobs/plan/', {'scope': str(self.scope.pk), 'doc_id': 'PRO-009', 'check': '1'})
        self.assertEqual(plan.data['against'], 'Ours.xlsx')
        result, report = self.run_list(check=True, clouds='scope')
        self.assertEqual({tag: row['Result'] for tag, row in self.tags(report, 'Check result').items()}, {
            'V-1001': 'Value differs', 'V-1004': 'Missing in the list', 'V-1003': 'In the list but outside the scope clouds',
            'V-5000': 'Not found on the drawings read'})
        self.assertIn(f'{EQUIPMENT}/Check/', result['files'][0]['path'])
        self.assertEqual(managed.read_bytes(entry), out.getvalue())
        self.assertNotIn('Drawing check', str([e.name for e in deliverables._files_below(self.scope, EQUIPMENT)]))

    def test_line_list_with_clouds_and_check(self):
        self.put(f'{PIDS}/A.pdf', cloud_pdf(sheets=1))
        with patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=RuntimeError('no key')):
            first = self.start([], doc_id='PRO-010', clouds='scope')
            self.assertEqual((first.data['result']['lines'], first.data['result']['outside']), (1, 1), first.data)
            second = self.start([], doc_id='PRO-010', check=True)
        self.assertEqual(second.data['result']['check']['counts'], {'Missing in the list': 1, 'OK': 1}, second.data)
