"""Phase 0 benchmark: python manage.py engineering_benchmark <manifest.json> [--engines ...] [--only line,equipment]

Scores the P&ID extraction engines and their pairs against an engineer-verified golden set and writes
<manifest folder>/results/benchmark-<timestamp>.json and .xlsx. AI calls are billed like any other AI use.
"""
import json
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.pid_checker_v2 import benchmark

DEFAULT_ENGINES = 'radai_text,vision:gemini,vision:claude,vision:openai'


class Command(BaseCommand):
    help = 'Score P&ID extraction engines (and pairs of engines) against a golden set.'

    def add_arguments(self, parser):
        parser.add_argument('manifest')
        parser.add_argument('--engines', default=DEFAULT_ENGINES,
                            help=f'Comma-separated, default {DEFAULT_ENGINES}')
        parser.add_argument('--only', default='', help='Deliverables to score: line,equipment,instrument')
        parser.add_argument('--out', default='', help='Results folder (default: <manifest folder>/results)')

    def handle(self, *args, manifest, engines, only, out, **options):
        path = Path(manifest)
        if not path.is_file():
            raise CommandError(f'No manifest at {path}')
        engine_list = [e.strip() for e in engines.split(',') if e.strip()]
        deliverables = [d.strip() for d in only.split(',') if d.strip()] or None
        report = benchmark.run(path, engine_list, deliverables, log=self.stdout.write)
        folder = Path(out) if out else path.parent / 'results'
        folder.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y%m%d-%H%M')
        (folder / f'benchmark-{stamp}.json').write_text(json.dumps(report, indent=2, default=str), encoding='utf-8')
        benchmark.write_excel(report, folder / f'benchmark-{stamp}.xlsx')
        for deliverable, rows in report['totals'].items():
            self.stdout.write(self.style.MIGRATE_HEADING(f'\n{deliverable}'))
            for name, row in rows.items():
                self.stdout.write(f'  {name:42} ' + '  '.join(f'{k}={v}' for k, v in row.items()))
        self.stdout.write(self.style.SUCCESS(f'\nResults: {folder / ("benchmark-" + stamp)}.json / .xlsx'))
