"""Export or import the analysis engine's capability questionnaire.

    manage.py analysis_engine_profile export [--output questionnaire.xlsx]
    manage.py analysis_engine_profile import <filled.xlsx> [--write]

Import validates every answer and prints the result; it changes the YAML only with --write.
"""
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.sales.analysis_engine.knowledge import (PROFILE_PATH, dump_profile, export_questionnaire,
                                                  import_questionnaire, load_profile)

DEFAULT_OUTPUT = PROFILE_PATH.with_name('capability_profile_questionnaire.xlsx')


class Command(BaseCommand):
    help = 'Export or import the capability questionnaire used by the tender analysis engine.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=('export', 'import'))
        parser.add_argument('path', nargs='?')
        parser.add_argument('--output', default=str(DEFAULT_OUTPUT))
        parser.add_argument('--write', action='store_true', help='Write the imported profile to the YAML file.')

    def handle(self, action, path=None, output=None, write=False, **options):
        if action == 'export':
            Path(output).write_bytes(export_questionnaire(load_profile()))
            self.stdout.write(f'Questionnaire written to {output}')
            return
        if not path:
            raise CommandError('Give the filled questionnaire to import.')
        profile, errors = import_questionnaire(Path(path).read_bytes())
        for error in errors:
            self.stderr.write(error)
        if errors:
            raise CommandError(f'{len(errors)} problem(s); the profile was not changed.')
        text = dump_profile(profile)
        if write:
            PROFILE_PATH.write_text(text, encoding='utf-8')
            self.stdout.write(f'Profile updated: {PROFILE_PATH}')
        else:
            self.stdout.write(text)
            self.stdout.write('Checked only. Run again with --write to update the profile.')
