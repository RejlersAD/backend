"""RADAI Intelligence chat: retrieval over project files (RAG), cacheable project context (CAG), model availability."""

import io
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from openpyxl import Workbook

from apps.file_replica import content, managed
from apps.file_replica.models import ReplicaChunk
from apps.file_replica.tests.test_managed import ManagedFilesBase


def pdf(*pages):
    from reportlab.pdfgen import canvas
    out = io.BytesIO()
    doc = canvas.Canvas(out)
    for lines in pages:
        for index, text in enumerate(lines):
            doc.drawString(40, 800 - index * 18, text)
        doc.showPage()
    doc.save()
    return out.getvalue()


def xlsx(rows):
    book = Workbook()
    for row in rows:
        book.active.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class ProjectRetrievalTests(ManagedFilesBase):

    def setUp(self):
        super().setUp()
        cache.clear()
        self.project = self.make_project(code='5900750', name='Retrieval')
        self.scope = managed.project_scope(self.project)
        self.root = self.scope.relative_path

    def put(self, path, data):
        entry, _ = managed.put_file(self.scope, f'{self.root}/{path}', data)
        return entry

    def test_files_are_indexed_on_upload_and_found_by_content(self):
        spec = self.put('4. Client Input Data/Basis of design.pdf', pdf(
            ['Introduction', 'General scope of work'],
            ['Design pressure of the slug catcher is 185 psig', 'Design temperature 29.8 degF']))
        self.put('2. Project Management/Contacts.xlsx', xlsx([['Name', 'Role'], ['A. Engineer', 'Lead process engineer']]))
        self.assertTrue(ReplicaChunk.objects.filter(entry=spec, location='page 2').exists())
        hits = content.search(self.scope, 'What is the design pressure of the slug catcher?')
        self.assertEqual(hits[0].entry_id, spec.pk)
        self.assertEqual(hits[0].location, 'page 2')
        self.assertEqual(content.search(self.scope, 'who is the lead process engineer')[0].location, 'sheet Sheet')
        indexed, readable = content.coverage(self.scope)
        self.assertGreaterEqual(indexed, 2)  # setup templates in this test are not real workbooks
        self.assertLessEqual(indexed, readable)

    def test_new_version_replaces_passages_and_trash_hides_them(self):
        entry = self.put('4. Client Input Data/Note.txt', b'pump P-101 rated 50 kW')
        self.put('4. Client Input Data/Note.txt', b'pump P-101 rated 75 kW')
        texts = [chunk.text for chunk in content.search(self.scope, 'pump rated')]
        self.assertEqual(texts, ['pump P-101 rated 75 kW'])
        managed.trash(managed.get_entry(self.scope, entry.relative_path))
        self.assertEqual(content.search(self.scope, 'pump rated'), [])

    def test_chat_context_uses_passages_and_a_cacheable_prefix(self):
        from apps.core.ai_project_files import project_file_context
        from apps.core.ai_workspace_models import AIWorkspace
        self.put('4. Client Input Data/Basis of design.pdf', pdf(['Scope'], ['Design pressure of the slug catcher is 185 psig']))
        workspace = AIWorkspace.objects.create(name='AI', owner=self.owner, enterprise_project=self.project)
        first = project_file_context(self.owner, workspace, 'design pressure of the slug catcher')
        self.assertIn('185 psig', first['text'])
        self.assertIn('page 2]', first['text'])
        self.assertEqual(first['sources'][0]['location'], 'page 2')
        self.assertIn('Basis of design.pdf', first['cache_prefix'])
        self.assertNotIn('185 psig', first['cache_prefix'])  # the prefix holds only stable context
        second = project_file_context(self.owner, workspace, 'who signed the contract?')
        self.assertEqual(first['cache_prefix'], second['cache_prefix'])  # identical across questions: cacheable


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class EstimateFromProjectFolderTests(ManagedFilesBase):
    """A man-hour estimate in a project chat is given the scope documents whole, not a few passages."""
    ASK = 'Estimate the Deliverable list with manhrs for Instrumentation and Telecom. Prepare Excel sheet.'
    PROPOSAL = '5. Engineering/5.5 Instrumentation & Control/Proposal'

    def setUp(self):
        super().setUp()
        cache.clear()
        self.project = self.make_project(code='5900760', name='Estimate')
        self.scope = managed.project_scope(self.project)
        from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceConversation
        self.workspace = AIWorkspace.objects.create(name='AI', owner=self.owner, enterprise_project=self.project)
        self.row = AIWorkspaceConversation.objects.create(workspace=self.workspace, owner=self.owner, title='Chat')
        long_page = [f'Clause 8.{n} the contractor shall issue document {n}' for n in range(40)]
        self.sow = self.put(f'{self.PROPOSAL}/P1_SOW Fire Design.pdf', pdf(*[[f'Page {n} marker-{n}'] + long_page for n in range(1, 9)]))
        kom = pdf(['Kick-off minutes', 'Telecom engineering is not applicable'])
        self.kom = self.put(f'{self.PROPOSAL}/Q-1 KOM.pdf', kom)
        self.put('1. Contract & Commercial/Q-1 KOM.pdf', kom)
        self.old = self.put(f'{self.PROPOSAL}/Manhour Estimate SOW Rev A.txt', b'old estimate 999 hours')
        self.note = self.put('4. Client Input Data/Area note.txt', b'Telecom deliverable list for area 5')

    def put(self, path, data):
        return managed.put_file(self.scope, f'{self.scope.relative_path}/{path}', data)[0]

    def names(self, question, **options):
        from apps.core.ai_project_files import cached_folder_index, estimate_files
        return [entry.name for _ref, entry in estimate_files(self.scope, cached_folder_index(self.scope)[1], question, **options)]

    def test_files_are_chosen_by_name_folder_or_scope(self):
        both = {'P1_SOW Fire Design.pdf', 'Q-1 KOM.pdf'}
        self.assertEqual((set(self.names(self.ASK)), len(self.names(self.ASK))), (both, 2))  # the copy is read once
        self.assertEqual(set(self.names(self.ASK + ' Check the proposal folder as source files.')), both)
        self.assertEqual(self.names(self.ASK + ' Use Area note.txt'), ['Area note.txt'])
        self.assertEqual(self.names(self.ASK + ' Start from Manhour Estimate SOW Rev A.txt'), [self.old.name])
        self.assertEqual(self.names(self.ASK, attached=True), [])  # the attached files are the scope
        self.assertEqual(self.names('Now add cost', attached=True, previous=[str(self.note.pk)]), ['Area note.txt'])

    def test_the_standard_hours_list_is_always_read_for_an_estimate(self):
        self.put('5. Engineering/Rejlers Standard Man-hours - DRAFT.txt', b'not approved yet')
        self.assertNotIn('Rejlers Standard Man-hours - DRAFT.txt', self.names(self.ASK))
        hours = self.put('5. Engineering/Rejlers Standard Man-hours.txt', b'Cause and effect chart 70 h').name
        self.assertEqual(set(self.names(self.ASK)), {'P1_SOW Fire Design.pdf', 'Q-1 KOM.pdf', hours})
        self.assertEqual(set(self.names(self.ASK + ' Use Area note.txt')), {'Area note.txt', hours})
        self.assertEqual(self.names(self.ASK, attached=True), [hours])
        self.assertEqual(self.names('Extract the tags', find_scope=False), [])  # other questions do not need it

    def test_blank_cells_keep_values_under_their_heading(self):
        import io
        from openpyxl import Workbook
        from apps.file_replica.content import extract_sections
        book = Workbook()
        for row in (['Ref', 'Sr', 'Eng', 'Des'], [None], ['SH-1', None, 33, None]):
            book.active.append(row)
        out = io.BytesIO()
        book.save(out)
        self.assertEqual(extract_sections('hours.xlsx', out.getvalue())[0][1], 'Ref | Sr | Eng | Des\nSH-1 |  | 33')

    def test_large_files_keep_the_opening_and_say_partial(self):
        from apps.core.ai_project_files import cached_folder_index, estimate_files, estimate_parts, estimate_text
        files = estimate_parts(estimate_files(self.scope, cached_folder_index(self.scope)[1], self.ASK))
        text, sources, read, total = estimate_text(self.scope, files, self.ASK, 9000)
        self.assertLessEqual(len(text), 9000)
        self.assertTrue(0 < read < total == 9)
        self.assertIn('marker-1', text)
        self.assertIn('not applicable', text)
        self.assertTrue(sources[0]['coverage']['partial'])
        whole = estimate_text(self.scope, files, self.ASK, 400000)[0]
        self.assertEqual(whole.count('issue document 17\n'), 8)  # overlapping passages are joined without repeats

    def ask(self, question, provider='anthropic', model='claude-opus-5-5'):
        from uuid import uuid4
        from rest_framework.test import APIRequestFactory, force_authenticate
        from rest_framework.decorators import api_view
        from apps.core import ai_workspace_views as views
        reply = {'answer': 'ok', 'provider': provider, 'model': model, 'token_usage': {}, 'stopped': ''}
        rows = [{'provider': provider, 'model_id': model, 'label': 'Model'}]
        request = APIRequestFactory().post('/', {'question': question, 'request_id': str(uuid4()), 'provider': provider,
                                                 'model': model}, format='json')
        force_authenticate(request, user=self.owner)
        view = api_view(['POST'])(lambda inner: views.send_conversation(inner, self.row, self.workspace))
        with patch.object(views, 'conversation_models', return_value=(rows, rows, False)), \
                patch.object(views, 'resolve_provider_credential', return_value=('synthetic', {})), \
                patch.object(views, 'get_provider_configuration', return_value={'ready': True}), \
                patch('apps.pid_checker_v2.services.radai_chat.answer_question', return_value=reply) as call:
            response = view(request)
        self.assertEqual(response.status_code, 200, response.data)
        return call.call_args.kwargs, response.data['conversation']['messages'][-1]

    def test_chat_gets_whole_scope_documents(self):
        seen, message = self.ask(self.ASK)  # the original PDFs, each once
        self.assertEqual(sorted(block['title'].split(' [')[0] for block in seen['document_blocks']), ['P1_SOW Fire Design.pdf', 'Q-1 KOM.pdf'])
        self.assertEqual((seen['documents'], seen['cache_documents']), ('', True))
        read = [row for row in message['sources'] if row.get('estimate')]
        self.assertEqual({(row['location'], row['viewed']) for row in read}, {('whole file', 8), ('whole file', 1)})
        self.assertEqual(self.ask('Now remove telecom')[0]['document_blocks'], seen['document_blocks'])
        self.row.messages.all().delete()
        with self.settings(RADAI_CLAUDE_VISUAL_FILES=False):
            self.check_text_only()

    def check_text_only(self):
        sent, message = self.ask(self.ASK)
        for page in range(1, 9):
            self.assertIn(f'marker-{page}', sent['documents'])
        self.assertIn('Telecom engineering is not applicable', sent['documents'])
        self.assertNotIn('999 hours', sent['documents'])
        self.assertTrue(sent['cache_documents'])
        self.assertIn('supplied in full', sent['context']['notes'])
        self.assertNotIn('marker-', sent['context']['summary'])  # not repeated as passages
        read = [row for row in message['sources'] if row.get('estimate')]
        self.assertEqual({row['location'] for row in read}, {'whole file'})
        self.assertEqual(read[0]['coverage'], {'selected_pages': 9, 'total_pages': 9, 'partial': False})
        again, _ = self.ask('Now remove telecom')  # a follow-up has the same files, so the provider can reuse them
        self.assertEqual(again['documents'], sent['documents'])

    def test_other_models_get_the_same_files_in_the_context(self):
        sent, _ = self.ask(self.ASK, 'gemini', 'gemini-3.8-flash')
        self.assertEqual(sent['documents'], '')
        self.assertIn('marker-8', sent['context']['document_excerpt'])
        self.assertGreater(sent['document_chars'], len(sent['context']['document_excerpt']))

    def test_ordinary_questions_and_missing_scope(self):
        sent, message = self.ask('Who attended the kick-off?')
        self.assertEqual(sent['documents'], '')
        self.assertFalse([row for row in message['sources'] if row.get('estimate')])
        for entry in managed.ReplicaEntry.objects.filter(scope=self.scope, name__regex='SOW|KOM'):
            managed.trash(entry)
        cache.clear()
        sent, _ = self.ask(self.ASK)
        self.assertIn('No scope of work or tender document was identified', sent['context']['notes'])


class PromptCacheTests(ManagedFilesBase):

    def test_stable_prefix_is_in_system_prompt_and_marked_for_claude_cache(self):
        from apps.pid_checker_v2.services import radai_chat
        captured = {}

        class FakeMessages:
            def create(self, **request):
                captured.update(request)
                usage = SimpleNamespace(input_tokens=10, output_tokens=2, cache_read_input_tokens=900, cache_creation_input_tokens=0)
                return SimpleNamespace(content=[SimpleNamespace(type='text', text='ok')], usage=usage, stop_reason='end_turn')

        class FakeAnthropic:
            def __init__(self, **kwargs):
                self.messages = FakeMessages()

        prefix = 'PROJECT FOLDER index ' + 'x' * 4000
        with patch('anthropic.Anthropic', FakeAnthropic):
            result = radai_chat.answer_question(question='hi', context={'page': 'radai_intelligence', 'cache_prefix': prefix},
                                                provider='claude', model='claude-sonnet-5-5', api_key='test-key')
        system = captured['system']
        self.assertIsInstance(system, list)
        self.assertEqual(system[0]['cache_control'], {'type': 'ephemeral'})
        self.assertTrue(system[0]['text'].rstrip().endswith('x' * 50))  # stable context is the end of the prefix
        self.assertNotIn(prefix, captured['messages'][-1]['content'])     # and not repeated in the message
        self.assertEqual(result['token_usage']['cached_input_tokens'], 900)


class ModelAvailabilityTests(ManagedFilesBase):

    def setUp(self):
        super().setUp()
        cache.clear()

    def test_out_of_credit_provider_is_skipped_and_marked(self):
        from apps.core import ai_workspace_views as views
        claude = {'provider': 'anthropic', 'model_id': 'claude-sonnet-5-5'}
        gemini = {'provider': 'gemini', 'model_id': 'gemini-3-flash-preview'}
        error = Exception('Error code: 400 - Your credit balance is too low to access the Anthropic API.')
        error.status_code = 402
        views.note_provider_failure(claude, error)
        self.assertEqual(views.provider_cooldown('anthropic')['reason'], 'credit')
        self.assertEqual(views.prefer_available([claude, gemini]), [gemini, claude])  # still tried last
        marked = views.mark_availability([claude, gemini, {'provider': 'auto', 'model_id': 'auto'}])
        self.assertEqual((marked[0]['available'], marked[0]['unavailable_label']), (False, 'Out of credit'))
        self.assertNotIn('available', marked[1])  # only unavailable rows are annotated
        self.assertNotIn('available', marked[2])

    def test_rate_limit_cools_down_briefly_and_free_sources_are_not_marked(self):
        from apps.core import ai_workspace_views as views
        limited = Exception('rate limit')
        limited.status_code = 429
        views.note_provider_failure({'provider': 'openai', 'model_id': 'gpt-4o'}, limited)
        self.assertEqual(views.provider_cooldown('openai')['reason'], 'limit')
        views.note_provider_failure({'provider': 'groq', 'model_id': 'x', 'free': True}, limited)
        self.assertIsNone(views.provider_cooldown('groq'))

    def test_wrapped_provider_error_still_reports_out_of_credit(self):
        from apps.core import ai_workspace_views as views
        from apps.core.ai_consumer_clients import AIProviderOperationError
        raw = Exception("Error code: 429 - {'error': {'message': 'You have no credits remaining.', 'code': 'insufficient_quota'}}")
        raw.status_code = 429
        wrapped = AIProviderOperationError(raw)
        self.assertNotIn('credits remaining', str(wrapped))  # provider text is not kept
        views.note_provider_failure({'provider': 'openai', 'model_id': 'gpt-4o'}, wrapped)
        self.assertEqual(views.provider_cooldown('openai')['reason'], 'credit')


class GeminiContextCacheTests(ManagedFilesBase):
    """Explicit Gemini context caching: created once, reused, and never at the cost of an answer."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def fake_client(self, *, refuse=False, expired_once=False):
        calls = {'created': 0, 'configs': []}

        class Caches:
            def create(self, model, config):
                if refuse:
                    raise RuntimeError('Cached content is too small. min_total_token_count=4096')
                calls['created'] += 1
                return SimpleNamespace(name=f'cachedContents/test-{calls["created"]}')

        class Models:
            def generate_content(self, model, contents, config):
                calls['configs'].append(config)
                if expired_once and config.cached_content and not calls.get('expired'):
                    calls['expired'] = True
                    raise RuntimeError('404 NOT_FOUND cached content')
                usage = SimpleNamespace(prompt_token_count=1200, candidates_token_count=5,
                                        cached_content_token_count=1100 if config.cached_content else 0)
                return SimpleNamespace(text='ok', usage_metadata=usage)

        class Client:
            def __init__(self, **kwargs):
                self.caches, self.models = Caches(), Models()
        return Client, calls

    def ask(self, client_cls, prefix='STABLE ' + 'x' * 6000):
        from apps.pid_checker_v2.services import radai_chat
        with patch('google.genai.Client', client_cls):
            return radai_chat.answer_question(question='hi', context={'page': 'radai_intelligence', 'cache_prefix': prefix},
                                              provider='gemini', model='gemini-3-flash-preview', api_key='test-key')

    def test_cache_is_created_then_reused(self):
        client, calls = self.fake_client()
        first, second = self.ask(client), self.ask(client)
        self.assertEqual(calls['created'], 1)
        self.assertEqual((first['token_usage']['gemini_cache'], second['token_usage']['gemini_cache']), ('created', 'hit'))
        self.assertEqual(second['token_usage']['cached_input_tokens'], 1100)
        self.assertEqual(calls['configs'][1].cached_content, 'cachedContents/test-1')
        self.assertIsNone(calls['configs'][1].system_instruction)  # the prompt is not sent again

    def test_expired_cache_still_answers_and_is_forgotten(self):
        client, calls = self.fake_client(expired_once=True)
        result = self.ask(client)
        self.assertEqual((result['answer'], result['token_usage']['gemini_cache']), ('ok', 'expired'))
        self.assertIsNotNone(calls['configs'][-1].system_instruction)  # answered with the full prompt
        self.assertEqual(self.ask(client)['token_usage']['gemini_cache'], 'created')  # a fresh cache next time

    def test_refused_or_small_prompts_answer_normally(self):
        client, calls = self.fake_client(refuse=True)
        self.assertEqual(self.ask(client)['token_usage']['gemini_cache'], 'refused')
        self.assertEqual(self.ask(client)['token_usage']['gemini_cache'], 'refused')  # not asked again for a while
        small_client, small_calls = self.fake_client()
        result = self.ask(small_client, prefix='short context')
        self.assertNotIn('gemini_cache', result['token_usage'])
        self.assertEqual(small_calls['created'], 0)


class ModelTimeoutCooldownTests(ManagedFilesBase):
    """A model that hangs or is overloaded is skipped for a while; its provider's other models still run."""

    def setUp(self):
        super().setUp()
        cache.clear()

    def test_unavailable_model_goes_last_but_provider_backup_stays_first(self):
        from apps.core import ai_workspace_views as views
        slow = {'provider': 'gemini', 'model_id': 'gemini-3.8-flash'}
        backup = {'provider': 'gemini', 'model_id': 'gemini-3-flash-preview'}
        timeout = Exception('The read operation timed out')
        views.note_provider_failure(slow, timeout)
        self.assertIsNone(views.provider_cooldown('gemini'))  # the provider itself is fine
        self.assertEqual(views.model_cooldown('gemini', 'gemini-3.8-flash')['reason'], 'unavailable')
        self.assertEqual(views.prefer_available([slow, backup]), [backup, slow])
        self.assertEqual(views.mark_availability([slow, backup])[0]['unavailable_label'], 'Busy (high demand)')


@override_settings(FILE_REPLICA_JOBS_INLINE=True)
class AttachedPidLineListTests(ManagedFilesBase):
    """A P&ID attached to the chat is saved into the P&ID folder when the line-list action runs."""

    def test_attached_pid_is_saved_and_read(self):
        import hashlib
        from django.core.files.base import ContentFile
        from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceAttachment, AIWorkspaceConversation
        from apps.file_replica.models import ReplicaJob
        from apps.file_replica.tests.test_managed import pid_pdf
        project = self.make_project(code='5901234', name='Sample')
        scope = managed.project_scope(project)
        workspace = AIWorkspace.objects.create(name='5901234', owner=self.owner, enterprise_project=project)
        conversation = AIWorkspaceConversation.objects.create(workspace=workspace, owner=self.owner, title='Chat')
        data = pid_pdf('4"-VG-5345-011503-X-N', '16"-PG-5140-031440-X-N')
        attachment = AIWorkspaceAttachment(conversation=conversation, user=self.owner, name='P16093_P&ID.pdf',
                                           size=len(data), content_type='application/pdf',
                                           sha256=hashlib.sha256(data).hexdigest())
        attachment.file.save('pid.pdf', ContentFile(data), save=False)
        attachment.save()
        self.addCleanup(attachment.file.storage.delete, attachment.file.name)  # keep the local store clean
        client = self.client_for(self.owner)
        body = {'scope': str(scope.pk), 'kind': 'line_list', 'params': {'attachments': ['P16093_P&ID.pdf']},
                'origin': {'ai_workspace': workspace.pk, 'conversation': conversation.pk}}
        from unittest.mock import patch as mock_patch
        with mock_patch('apps.pid_checker_v2.services.vision_extractor.extract_line_tags_via_vision', side_effect=RuntimeError('no key')):
            response = client.post('/api/v1/file-replica/jobs/', body, format='json')  # no paid AI call in tests
        self.assertEqual(response.status_code, 201, response.data)
        job = ReplicaJob.objects.get(pk=response.data['id'])
        self.assertEqual((job.status, job.result['lines']), ('completed', 2), job.error)
        self.assertIsNotNone(managed.get_entry(scope, f'{scope.relative_path}/5. Engineering/5.1 Process/PRO-006 P&IDs/P16093_P&ID.pdf'))
        # Only the person's own attachments, from that conversation.
        stranger = self.client_for(self.outsider)
        self.assertIn(stranger.post('/api/v1/file-replica/jobs/', body, format='json').status_code, (400, 403, 404))
        body['params'] = {'attachments': ['not-attached.pdf']}
        self.assertEqual(client.post('/api/v1/file-replica/jobs/', body, format='json').status_code, 400)
