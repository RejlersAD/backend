"""Set up (or complete) RADAI-managed project folders from the Project Setup Standard.

    python manage.py setup_project_files --project 72          # one project
    python manage.py setup_project_files --all                 # every project without a completed folder
    python manage.py setup_project_files --all --dry-run       # list what would be set up

Only adds missing folders and files; never overwrites or deletes.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.core.project_models import Project
from apps.file_replica import managed


class Command(BaseCommand):
    help = 'Create missing project folders and files from the Project Setup Standard.'

    def add_arguments(self, parser):
        parser.add_argument('--project', type=int, action='append', default=[])
        parser.add_argument('--all', action='store_true')
        parser.add_argument('--dry-run', action='store_true')

    def handle(self, *args, **options):
        if not options['project'] and not options['all']:
            raise CommandError('Give --project <id> (repeatable) or --all.')
        projects = Project.objects.filter(is_deleted=False).order_by('code')
        if options['project']:
            projects = projects.filter(pk__in=options['project'])
        for project in projects:
            scope = managed.project_scope(project)
            if options['all'] and not options['project'] and scope and scope.setup_status == 'completed':
                continue
            if options['dry_run']:
                self.stdout.write(f'Would set up {project.pk}: {managed.project_folder_name(project)}')
                continue
            result = managed.setup_project(project)
            if result['status'] != 'completed':
                raise CommandError(result.get('detail') or result['status'])
            self.stdout.write(f"{project.pk}: {result['folder']} (+{result['folders']} folders, +{result['files']} files)"
                              + (f" warnings: {'; '.join(result['warnings'])}" if result['warnings'] else ''))
