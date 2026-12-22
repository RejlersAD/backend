"""Import the master Payroll Excel and optionally generate a Draft run.

Examples
--------
# Seed master roster only (no run)
python manage.py import_payroll_excel /tmp/payroll.xlsx --mode master

# Full import: master + adjustments + generate Draft PayrollRun
python manage.py import_payroll_excel /tmp/payroll.xlsx --year 2026 --month 4 --mode full

# Adjustments only (run must already exist)
python manage.py import_payroll_excel /tmp/adjustments.xlsx --year 2026 --month 4 --mode adjustments
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.payroll_engine.models import PayrollRun
from apps.payroll_engine.services import excel_import, run_generator


class Command(BaseCommand):
    help = 'Import master roster Excel into the Payroll Engine.'

    def add_arguments(self, parser):
        parser.add_argument('path', help='Path to the .xlsx file.')
        parser.add_argument('--year', type=int, default=None)
        parser.add_argument('--month', type=int, default=None)
        parser.add_argument('--mode', choices=['master', 'adjustments', 'full'],
                            default='master')
        parser.add_argument('--regenerate', action='store_true',
                            help='With --mode=full, overwrite an existing Draft run.')

    def handle(self, *args, **opts):
        path = opts['path']
        mode = opts['mode']
        year = opts.get('year')
        month = opts.get('month')

        if mode in ('full', 'adjustments') and not (year and month):
            raise CommandError('--year and --month are required for this mode.')

        if mode == 'master':
            summary = excel_import.import_master_roster(path)
        elif mode in ('adjustments', 'full'):
            run_exists = PayrollRun.objects.filter(year=year, month=month).exists()
            try:
                # One transaction: a failed build leaves salaries and items unchanged.
                with transaction.atomic():
                    if mode == 'full':
                        summary = excel_import.import_full_payroll(path, year, month)
                    else:
                        summary = excel_import.import_adjustments(path, year, month)
                    run = None
                    if mode == 'full' or run_exists:
                        run = run_generator.generate_monthly_run(
                            year, month, overwrite=opts['regenerate'] or mode == 'adjustments',
                            note=f'Imported from {path}' if mode == 'full' else '',
                        )
            except (run_generator.GenerationError, excel_import.PayrollIdentityConflict,
                    excel_import.PayrollImportConflict) as exc:
                raise CommandError(f'Nothing was imported: {exc}')
            if run:
                self.stdout.write(self.style.SUCCESS(
                    f'PayrollRun {run.cycle_code} built: '
                    f'{run.employee_count} employees, net total {run.total_net}.'
                ))
        else:
            raise CommandError(f'Unknown mode: {mode}')

        for k, v in summary.as_dict().items():
            self.stdout.write(f'  {k}: {v}')
        self.stdout.write(self.style.SUCCESS('Done.'))
