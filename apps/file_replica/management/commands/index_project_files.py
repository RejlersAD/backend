"""Build the chat search index (passages) of project files.

    python manage.py index_project_files              # every RADAI-managed project folder
    python manage.py index_project_files --project 72 # one enterprise project
    python manage.py index_project_files --rebuild    # re-extract even files already indexed
"""
from django.core.management.base import BaseCommand

from apps.file_replica.content import index_entry, indexable
from apps.file_replica.models import ReplicaChunk, ReplicaEntry


class Command(BaseCommand):
    help = 'Index the text of RADAI-managed project files for RADAI Intelligence chat.'

    def add_arguments(self, parser):
        parser.add_argument('--project', type=int, action='append', default=[])
        parser.add_argument('--rebuild', action='store_true')

    def handle(self, *args, **options):
        files = ReplicaEntry.objects.filter(source__mode='managed', deleted_at__isnull=True, is_directory=False)
        if options['project']:
            files = files.filter(scope__project_id__in=options['project'])
        done = passages = 0
        for entry in files.select_related('current_version').order_by('scope_id', 'relative_path'):
            if not indexable(entry):
                continue
            if options['rebuild']:
                ReplicaChunk.objects.filter(entry=entry).delete()
            passages += index_entry(entry)
            done += 1
        self.stdout.write(self.style.SUCCESS(f'Indexed {done} files, {passages} passages.'))
