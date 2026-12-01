"""Load the Project Setup Standard into RADAI from a copy of R:\Projects\RADAI\Project Setup Tool.

    python manage.py import_project_setup_standard "<folder or .zip of Project Setup Tool>"

Only the parts that drive project setup are imported (Folder Structure.csv, the Deliverables Register
and log templates, Standard Templates and the Filing Matrix). Running it again adds new versions of
changed files; nothing is deleted. After import, administrators edit the standard in RADAI.
"""
import zipfile
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.file_replica import managed


class Command(BaseCommand):
    help = 'Import the Project Setup Standard (folders and templates) used to set up new projects.'

    def add_arguments(self, parser):
        parser.add_argument('path', help='Project Setup Tool folder, or a .zip of it')

    def handle(self, *args, **options):
        path = Path(options['path'])
        files = {}
        if path.is_dir():
            for item in path.rglob('*'):
                if item.is_file():
                    files[item.relative_to(path).as_posix()] = item.read_bytes()
        elif path.is_file() and zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                names = [n for n in archive.namelist() if not n.endswith('/')]
                # Accept a zip whose entries start with 'Project Setup Tool/' or not.
                prefix = managed.STANDARD_ROOT + '/'
                for name in names:
                    rel = name[len(prefix):] if name.startswith(prefix) else name
                    files[rel] = archive.read(name)
        else:
            raise CommandError(f'Not a folder or zip file: {path}')
        scope, count = managed.import_standard(files)
        folders = managed.standard_folders(scope) or []
        if not folders:
            raise CommandError(f'Imported {count} files, but "{managed.FOLDER_CSV}" was not found or has no Path rows.')
        self.stdout.write(self.style.SUCCESS(f'Standard ready: {count} files, {len(folders)} folders per project.'))
