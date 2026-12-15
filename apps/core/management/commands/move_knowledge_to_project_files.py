"""Move RAD Intelligence Knowledge uploads into the linked project folder, pinned "Use in chat".

    python manage.py move_knowledge_to_project_files            # dry run: what would move, where
    python manage.py move_knowledge_to_project_files --apply    # do it

Only AI projects linked to an enterprise project that has a RADAI-managed project folder are moved; the latest
version of each Knowledge file is copied to '<project>/4. Client Input Data/' (setting AI_KNOWLEDGE_FOLDER) (an existing file of the
same name gets it as a new version), pinned for chat, and the Knowledge copy is archived. Nothing is deleted: the
archived Knowledge rows and their stored files stay, and every move is recorded in the folder's change history
(action 'knowledge_move', with the Knowledge document id). Running it again moves only what is left.
"""
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone


class Command(BaseCommand):
    help = 'Move Knowledge files of linked AI projects into their project folders (pinned for chat).'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true', help='Make the changes (default is a dry run).')
        parser.add_argument('--workspace', type=int, help='Only this AI project id.')

    def handle(self, *args, apply=False, workspace=None, **options):
        from apps.core.ai_project_files import KNOWLEDGE_FOLDER
        from apps.core.ai_workspace_models import AIWorkspace, AIWorkspaceDocument
        from apps.file_replica import managed
        from apps.file_replica.models import ReplicaChange

        workspaces = AIWorkspace.objects.filter(archived_at__isnull=True)
        if workspace:
            workspaces = workspaces.filter(pk=workspace)
        moved = skipped = 0
        for ws in workspaces.order_by('pk'):
            docs = AIWorkspaceDocument.objects.filter(workspace=ws, archived_at__isnull=True).order_by('name', '-version')
            latest = {}
            for doc in docs:
                latest.setdefault(doc.name, doc)
            if not latest:
                continue
            scope = managed.project_scope(ws.enterprise_project) if ws.enterprise_project_id else None
            if not scope or scope.setup_status != 'completed':
                skipped += len(latest)
                self.stdout.write(f'- AI project {ws.pk} "{ws.name}": {len(latest)} file(s) stay in Knowledge '
                                  f'({"not linked to a project" if not ws.enterprise_project_id else "project has no folder yet"}).')
                continue
            folder = f'{scope.relative_path}/{KNOWLEDGE_FOLDER}'
            for name, doc in latest.items():
                self.stdout.write(f'  AI project {ws.pk}: {name} (v{doc.version}) -> {folder}/{name}')
                moved += 1
                if not apply:
                    continue
                with doc.file.open('rb') as stream:
                    content = stream.read()
                with transaction.atomic():
                    managed.ensure_folder(scope, folder, actor=doc.uploaded_by)
                    entry, _created = managed.put_file(scope, f'{folder}/{name}', content, actor=doc.uploaded_by)
                    entry.use_in_chat = True
                    entry.save(update_fields=['use_in_chat'])
                    ReplicaChange.objects.create(scope=scope, entry=entry, actor=doc.uploaded_by, action='knowledge_move',
                                                 path=entry.relative_path,
                                                 detail={'knowledge_document': doc.pk, 'version': doc.version,
                                                         'sha256': doc.sha256, 'ai_workspace': ws.pk})
                    # Archive every Knowledge version of this file: the project folder is now the one copy.
                    AIWorkspaceDocument.objects.filter(workspace=ws, name=name, archived_at__isnull=True).update(
                        archived_at=timezone.now())
                from apps.file_replica.content import schedule_index
                schedule_index(entry)
        if apply:
            self.stdout.write(self.style.SUCCESS(f'Moved {moved} file(s) into project folders, pinned for chat.'))
        else:
            self.stdout.write(self.style.WARNING(f'Dry run: {moved} file(s) would move. Nothing changed; add --apply.'))
        if skipped:
            self.stdout.write(f'{skipped} file(s) stay in Knowledge (AI projects without a project folder).')
