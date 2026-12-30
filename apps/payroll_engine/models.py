"""Payroll Engine models.

Fresh schema, independent of apps.finance.salary_models. All choice
strings are sourced from apps.payroll_engine.catalog so they stay
soft-coded.
"""
from __future__ import annotations
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.utils import timezone

from . import catalog
from .config import DEFAULT_EMPLOYEE_HOURS


def _choices_from(catalog_list, code_key='code', label_key='label'):
    """Convert a catalog list-of-dicts into Django choices tuple."""
    return [(item[code_key], item[label_key]) for item in catalog_list]


ZERO = Decimal('0.00')


# ════════════════════════════════════════════════════════════════════
# Employee master roster
# ════════════════════════════════════════════════════════════════════
class PayrollEmployee(models.Model):
    """One row per employee on the payroll. Source of truth for the
    monthly run generator. Decoupled from auth.User so contractors and
    historical employees can also be tracked.
    """
    employee_no = models.CharField(max_length=50, unique=True, db_index=True,
                                   db_column='employee_number')
    employee = models.OneToOneField(
        'hr_core.EmployeeMaster', db_column='id', primary_key=True,
        on_delete=models.DO_NOTHING, related_name='+',
        help_text='Canonical EmployeeMaster row exposed through the payroll API.',
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='+',
    )

    full_name = models.CharField(max_length=255, db_index=True, db_column='payroll_full_name')
    emirates_id = models.CharField(max_length=32, blank=True, default='', db_column='payroll_emirates_id')
    mol_no = models.CharField(max_length=32, blank=True, default='', db_column='payroll_mol_no')

    # Banking
    iban = models.CharField(max_length=64, blank=True, default='')
    bank_name = models.CharField(max_length=128, blank=True, default='')
    routing_code = models.CharField(max_length=64, blank=True, default='', db_column='payroll_routing_code')

    # Org
    department = models.CharField(max_length=128, blank=True, default='', db_index=True)
    discipline = models.CharField(max_length=128, blank=True, default='', db_column='payroll_discipline')
    designation = models.CharField(max_length=128, blank=True, default='')
    grade = models.CharField(max_length=128, blank=True, default='', db_column='payroll_grade')
    nationality_group = models.CharField(max_length=64, blank=True, default='', db_column='payroll_nationality_group')

    joining_date = models.DateField(null=True, blank=True, db_column='join_date')
    leaving_date = models.DateField(null=True, blank=True, db_column='exit_date')

    # Contracted hours per month (soft-coded default in config.DEFAULT_EMPLOYEE_HOURS)
    hours = models.DecimalField(max_digits=8, decimal_places=2, default=DEFAULT_EMPLOYEE_HOURS, db_column='payroll_hours')

    # Fixed earnings (monthly defaults)
    basic = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, db_column='payroll_basic')
    housing = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, db_column='payroll_housing')
    transport = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, db_column='payroll_transport')
    home_leave = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO, db_column='payroll_home_leave')

    default_payment_mode = models.CharField(
        max_length=32,
        choices=_choices_from(catalog.PAYMENT_MODES),
        default=catalog.DEFAULT_PAYMENT_MODE,
        db_column='payroll_payment_mode',
    )

    is_active = models.BooleanField(default=True, db_index=True, db_column='payroll_enabled')
    effective_from = models.DateField(null=True, blank=True, db_column='payroll_effective_from')
    effective_to = models.DateField(null=True, blank=True, db_column='payroll_effective_to')

    notes = models.TextField(blank=True, default='', db_column='payroll_notes')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='payroll_employees_created',
    )

    class Meta:
        managed = False
        db_table = 'hr_employee_master'
        verbose_name = 'Payroll Employee'
        ordering = ('full_name',)

    def __str__(self) -> str:
        return f'{self.employee_no} — {self.full_name}'

    @property
    def default_gross(self) -> Decimal:
        # Historical/imported production rows can pre-date the current
        # non-null constraints.  Treat missing components as zero so one
        # legacy row cannot make the employee detail endpoint return 500.
        return sum((
            self.basic or ZERO,
            self.housing or ZERO,
            self.transport or ZERO,
            self.home_leave or ZERO,
        ), ZERO)


# ════════════════════════════════════════════════════════════════════
# PayrollRun (one per month)
# ════════════════════════════════════════════════════════════════════
class PayrollRun(models.Model):
    """One PayrollRun per (year, month). Aggregates Payslip rows."""
    year = models.PositiveSmallIntegerField(db_index=True)
    month = models.PositiveSmallIntegerField(db_index=True)
    cycle_code = models.CharField(max_length=10, db_index=True)  # 'YYYY-MM'

    status = models.CharField(
        max_length=32,
        choices=_choices_from(catalog.WORKFLOW_STATUSES),
        default=catalog.Status.DRAFT,
        db_index=True,
    )

    # Aggregated totals (denormalised for fast dashboards)
    employee_count = models.PositiveIntegerField(default=0)
    total_gross = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_deductions = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    total_net = models.DecimalField(max_digits=14, decimal_places=2, default=ZERO)
    # Sum of live biometric hours across every payslip in this run, and
    # the same expressed as days (hours ÷ HOURS_PER_WORKDAY, default 9).
    total_hours = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total_days = models.DecimalField(max_digits=10, decimal_places=2, default=ZERO)

    # Total working days in this calendar month — set by HR at generation time.
    # Defaults to catalog.DEFAULT_WORKING_DAYS_PER_MONTH (22 UAE standard).
    # Stored on the run so it is available for salary computations and the
    # Excel master export without recalculation.
    working_days_in_month = models.PositiveSmallIntegerField(
        default=22,
        help_text='Total working days in this payroll month (HR-entered at generation). Default 22.',
    )

    # How this run was created — soft-coded; drives the UI badge.
    # 'system' = generated from live employee/timesheet data via the engine
    # 'import' = generated by uploading a master Excel file
    source_type = models.CharField(
        max_length=20,
        choices=[('system', 'System Generated'), ('import', 'Imported from File')],
        default='system', db_index=True,
        help_text='Origin of this run (system-generated vs imported from Excel).',
    )

    # Count of official public holidays for this calendar month, auto-computed
    # at run generation from the PublicHoliday register (apps.payroll).
    # Region filtered by catalog.DEFAULT_PH_REGION (default: 'AE').
    # Same value for every payslip in the run — displayed in the payslip table
    # so reviewers can verify salary computations at a glance.
    public_holidays_in_month = models.PositiveSmallIntegerField(
        default=0,
        help_text='Official public holidays in this payroll month (auto-computed from PH register at generation).',
    )

    # ════════════════════════════════════════════════════════════════════
    # Attendance snapshot — auditable basis captured for this Draft run.
    # Draft regeneration may replace it. Attendance anomalies are advisory
    # review warnings and do not block workflow transitions.
    # ════════════════════════════════════════════════════════════════════
    attendance_snapshot = models.JSONField(
        default=dict, blank=True,
        help_text='Per-employee attendance facts captured for this run '
                  '(present_days, absent_days, ot_hours, status, '
                  'last_synced_at).',
    )
    attendance_snapshot_at = models.DateTimeField(
        null=True, blank=True,
        help_text='When the attendance snapshot was captured for this run.',
    )
    attendance_complete_pct = models.DecimalField(
        max_digits=5, decimal_places=2, default=0,
        help_text='% of active employees with complete attendance data for '
                  'this run month (0-100).',
    )

    # Timestamps for each transition
    generated_at = models.DateTimeField(null=True, blank=True)
    hr_approved_at = models.DateTimeField(null=True, blank=True)
    finance_approved_at = models.DateTimeField(null=True, blank=True)
    released_at = models.DateTimeField(null=True, blank=True)

    hr_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_runs_hr_approved',
    )
    finance_approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_runs_finance_approved',
    )
    released_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_runs_released',
    )

    notes = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_runs_created',
    )

    class Meta:
        db_table = 'payroll_engine_run'
        verbose_name = 'Payroll Run'
        ordering = ('-year', '-month')
        constraints = [
            models.UniqueConstraint(fields=['year', 'month'], name='uq_payroll_run_year_month'),
        ]

    def __str__(self) -> str:
        return f'PayrollRun {self.cycle_code} [{self.status}]'

    def save(self, *args, **kwargs):
        if not self.cycle_code:
            self.cycle_code = f'{self.year:04d}-{self.month:02d}'
        super().save(*args, **kwargs)

    @property
    def is_editable(self) -> bool:
        return self.status == catalog.Status.DRAFT

    @property
    def is_terminal(self) -> bool:
        return catalog.is_terminal(self.status)


class PayrollConsolidationArchive(models.Model):
    """Immutable evidence for duplicate payslips removed during consolidation."""
    run = models.ForeignKey(PayrollRun, on_delete=models.PROTECT,
                            related_name='consolidation_archives')
    employee = models.ForeignKey('hr_core.EmployeeMaster', on_delete=models.PROTECT,
                                 related_name='+')
    legacy_payslip_id = models.BigIntegerField()
    snapshot = models.JSONField(default=dict)
    archived_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'payroll_engine_consolidation_archive'
        ordering = ('-archived_at',)


# ════════════════════════════════════════════════════════════════════
# Payslip (one per run × employee)
# ════════════════════════════════════════════════════════════════════
class Payslip(models.Model):
    run = models.ForeignKey(
        PayrollRun, on_delete=models.CASCADE, related_name='payslips',
    )
    employee = models.ForeignKey(
        'hr_core.EmployeeMaster', on_delete=models.PROTECT, related_name='payroll_payslips',
    )

    # Snapshot of contracted hours at run time
    hours = models.DecimalField(max_digits=8, decimal_places=2, default=DEFAULT_EMPLOYEE_HOURS)
    # Live work-days derived from hours (hours ÷ HOURS_PER_WORKDAY).
    # Recomputed whenever ``hours`` changes via the calculator service.
    days = models.DecimalField(max_digits=8, decimal_places=2, default=Decimal('0.00'))

    # ════════════════════════════════════════════════════════════════════
    # Attendance facts — captured input for payroll review and release control.
    # Populated from the immutable attendance snapshot at generation time.
    # ════════════════════════════════════════════════════════════════════
    present_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Days present (biometric + approved WFH + site visits) '
                  'from the attendance snapshot.',
    )
    absent_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Days absent from the attendance snapshot.',
    )
    ot_hours = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Overtime hours from the attendance snapshot.',
    )
    attendance_status = models.CharField(
        max_length=16, default='missing', db_index=True,
        help_text='complete / partial / missing — whether attendance data '
                  'exists for this employee in the snapshot.',
    )

    # Leave days sourced from the Leave module (apps.payroll.LeaveRequest) for
    # the payroll month.  Populated at run generation from approved leave requests
    # linked by employee_code.  Soft-coded categories live in catalog.py.
    annual_leave_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Approved Annual Leave days taken in this payroll month.',
    )
    unpaid_leave_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Approved Unpaid Leave days taken in this payroll month.',
    )
    # Per-payslip public holiday count — seeded from run.public_holidays_in_month
    # at generation time.  Editable per-payslip so HR can correct individual records
    # without regenerating the entire run.
    public_holiday_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Public holiday days for this employee in this payroll month.',
    )
    
    # Total worked days (for payroll calculation) — auto-computed from formula:
    # Total Worked Days = (Hours ÷ Hours per Day) + Public Holidays + Annual Leave
    # Hours per Day depends on nationality: Emirates (basic only) = 8h, Others = 9h
    # This represents total credited days for salary purposes (excludes unpaid leave)
    total_worked_days = models.DecimalField(
        max_digits=8, decimal_places=2, default=Decimal('0.00'),
        help_text='Total worked days = (Hours ÷ Hours/Day) + Public Holidays + Annual Leave. Auto-calculated.',
    )

    # Fixed earnings (4 standard columns)
    basic = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    housing = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    transport = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    home_leave = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    # Aggregates (recomputed on save / by calculator)
    other_earnings = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    gross_earnings = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    total_deductions = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)
    net_payable = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    payment_mode = models.CharField(
        max_length=32,
        choices=_choices_from(catalog.PAYMENT_MODES),
        default=catalog.DEFAULT_PAYMENT_MODE,
    )

    # Snapshot fields (preserve employee state at run time)
    snapshot_full_name = models.CharField(max_length=255, blank=True, default='')
    snapshot_department = models.CharField(max_length=128, blank=True, default='')
    snapshot_designation = models.CharField(max_length=128, blank=True, default='')
    snapshot_iban = models.CharField(max_length=64, blank=True, default='')
    snapshot_joining_date = models.DateField(null=True, blank=True)

    status = models.CharField(
        max_length=32,
        choices=_choices_from(catalog.WORKFLOW_STATUSES),
        default=catalog.Status.DRAFT,
        db_index=True,
    )

    notes = models.TextField(blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'payroll_engine_payslip'
        verbose_name = 'Payslip'
        ordering = ('snapshot_full_name',)
        constraints = [
            models.UniqueConstraint(fields=['run', 'employee'], name='uq_payslip_run_employee'),
        ]
        indexes = [
            models.Index(fields=['run', 'status']),
        ]

    def __str__(self) -> str:
        return f'Payslip {self.run.cycle_code} — {self.snapshot_full_name}'


# ════════════════════════════════════════════════════════════════════
# PayslipLineItem (free-form earning / deduction rows)
# ════════════════════════════════════════════════════════════════════
class PayslipLineItem(models.Model):
    payslip = models.ForeignKey(
        Payslip, on_delete=models.CASCADE, related_name='line_items',
    )

    kind = models.CharField(
        max_length=16,
        choices=_choices_from(catalog.LINE_ITEM_KINDS),
        db_index=True,
    )
    component_code = models.CharField(max_length=64, db_index=True)
    label = models.CharField(max_length=128)
    description = models.TextField(blank=True, default='')
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    source = models.CharField(
        max_length=16,
        choices=_choices_from(catalog.LINE_ITEM_SOURCES),
        default=catalog.LineItemSource.MANUAL,
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_line_items_created',
    )

    class Meta:
        db_table = 'payroll_engine_line_item'
        verbose_name = 'Payslip Line Item'
        ordering = ('kind', 'component_code')
        indexes = [
            models.Index(fields=['payslip', 'kind']),
        ]

    def __str__(self) -> str:
        return f'{self.kind}:{self.component_code} {self.amount}'


# ════════════════════════════════════════════════════════════════════
# PayrollAdjustment (pre-staged for an upcoming run)
# ════════════════════════════════════════════════════════════════════
class PayrollAdjustment(models.Model):
    """Pending earning/deduction queued for a future PayrollRun.
    Materialised into PayslipLineItem by run_generator.
    """
    employee = models.ForeignKey(
        'hr_core.EmployeeMaster', on_delete=models.CASCADE, related_name='payroll_adjustments',
    )
    target_year = models.PositiveSmallIntegerField(db_index=True)
    target_month = models.PositiveSmallIntegerField(db_index=True)

    kind = models.CharField(
        max_length=16,
        choices=_choices_from(catalog.LINE_ITEM_KINDS),
    )
    component_code = models.CharField(max_length=64)
    label = models.CharField(max_length=128)
    description = models.TextField(blank=True, default='')
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO)

    status = models.CharField(
        max_length=16,
        choices=_choices_from(catalog.ADJUSTMENT_STATUSES),
        default=catalog.AdjustmentStatus.PENDING,
        db_index=True,
    )
    applied_to = models.ForeignKey(
        Payslip, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='applied_adjustments',
    )
    applied_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_adjustments_created',
    )

    class Meta:
        db_table = 'payroll_engine_adjustment'
        verbose_name = 'Payroll Adjustment'
        ordering = ('-target_year', '-target_month', 'employee')
        indexes = [
            models.Index(fields=['target_year', 'target_month', 'status']),
            models.Index(fields=['employee', 'status']),
        ]

    def __str__(self) -> str:
        return f'Adj {self.employee.employee_no} {self.target_year}-{self.target_month:02d} {self.kind} {self.amount}'


# ════════════════════════════════════════════════════════════════════
# WorkflowLog (immutable audit trail)
# ════════════════════════════════════════════════════════════════════
class PayrollWorkflowLog(models.Model):
    run = models.ForeignKey(
        PayrollRun, on_delete=models.CASCADE, related_name='workflow_logs',
    )
    from_status = models.CharField(max_length=32, blank=True, default='')
    to_status = models.CharField(max_length=32)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_engine_workflow_actions',
    )
    note = models.TextField(blank=True, default='')
    at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'payroll_engine_workflow_log'
        verbose_name = 'Payroll Workflow Log'
        ordering = ('-at',)

    def __str__(self) -> str:
        return f'{self.run.cycle_code} {self.from_status}→{self.to_status} @ {self.at:%Y-%m-%d %H:%M}'


# ════════════════════════════════════════════════════════════════════
# PayslipLineItemChangeLog (track all line item modifications)
# ════════════════════════════════════════════════════════════════════
class PayslipLineItemChangeLog(models.Model):
    """Immutable audit trail for all PayslipLineItem create/update/delete operations.
    
    Tracks who changed what, when, for complete payroll transparency and compliance.
    Soft-coded action types via catalog for future extensibility.
    """
    ACTION_CHOICES = [
        ('created', 'Created'),
        ('updated', 'Updated'),
        ('deleted', 'Deleted'),
    ]

    payslip = models.ForeignKey(
        Payslip, on_delete=models.CASCADE, related_name='line_item_changes',
    )
    line_item = models.ForeignKey(
        PayslipLineItem, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='change_logs',
        help_text='NULL when line item is deleted.',
    )
    
    # Action performed
    action = models.CharField(max_length=16, choices=ACTION_CHOICES, db_index=True)
    
    # Who performed the action
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_line_item_changes',
    )
    
    # Snapshot of values before and after (for updates)
    old_values = models.JSONField(default=dict, blank=True, help_text='State before change (for updates/deletes)')
    new_values = models.JSONField(default=dict, blank=True, help_text='State after change (for creates/updates)')
    
    # Metadata
    at = models.DateTimeField(default=timezone.now, db_index=True)
    note = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'payroll_engine_line_item_change_log'
        verbose_name = 'Payslip Line Item Change Log'
        verbose_name_plural = 'Payslip Line Item Change Logs'
        ordering = ('-at',)
        indexes = [
            models.Index(fields=['payslip', '-at']),
            models.Index(fields=['actor', '-at']),
            models.Index(fields=['action', '-at']),
        ]

    def __str__(self) -> str:
        emp = self.payslip.snapshot_full_name or f'Emp#{self.payslip.employee.employee_no}'
        kind = self.new_values.get('kind') or self.old_values.get('kind') or ''
        label = self.new_values.get('label') or self.old_values.get('label') or ''
        return f'{emp} — {self.action} {kind}:{label} @ {self.at:%Y-%m-%d %H:%M}'


# ════════════════════════════════════════════════════════════════════# RunUpload — store imported external files (ValueFrame / Sympa) per run
# ╕══════════════════════════════════════════════════════════════════
class PayrollRunUpload(models.Model):
    """
    Tracks every external file (ValueFrame / Sympa / Generic) uploaded to a run.
    Parsing results are applied directly to Draft payslips.
    Files are stored in S3 for audit purposes.
    Field mapping is controlled by catalog.EXTERNAL_IMPORT_FIELD_MAP.
    """
    FILE_TYPE_CHOICES = [
        ('valueframe', 'ValueFrame (hours + leave)'),
        ('sympa',      'Sympa (salary components)'),
        ('generic',    'Generic XLSX'),
    ]
    STATUS_CHOICES = [
        ('applied', 'Applied'),
        ('failed',  'Failed'),
    ]

    run               = models.ForeignKey(PayrollRun, on_delete=models.CASCADE,
                            related_name='uploads')
    file_type         = models.CharField(max_length=20, choices=FILE_TYPE_CHOICES,
                            default='valueframe')
    original_filename = models.CharField(max_length=255)
    s3_key            = models.CharField(max_length=500, blank=True)
    uploaded_by       = models.ForeignKey(
                            settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                            null=True, blank=True, related_name='payroll_run_uploads')
    uploaded_at       = models.DateTimeField(auto_now_add=True)
    rows_matched      = models.PositiveIntegerField(default=0)
    rows_updated      = models.PositiveIntegerField(default=0)
    unmatched         = models.JSONField(default=list, blank=True,
                            help_text='employee_no / names not found in this run')
    updated_fields    = models.JSONField(default=list, blank=True,
                            help_text='list of payslip field names that were written')
    status            = models.CharField(max_length=20, choices=STATUS_CHOICES,
                            default='applied')
    error_message     = models.TextField(blank=True)

    class Meta:
        db_table = 'payroll_engine_run_upload'
        ordering = ['-uploaded_at']

    def __str__(self):
        return f'{self.run.cycle_code} — {self.file_type} — {self.original_filename}'


# ╒══════════════════════════════════════════════════════════════════# Comparison — reconcile a Run against an external HR file
# (e.g. ValueFrame timesheet, Sympa salary master)
# ════════════════════════════════════════════════════════════════════
class PayrollComparison(models.Model):
    """One upload = one comparison job. Diff rows live in the related
    ``rows`` reverse relation so the summary can stay tabular while the
    individual variances are paginated.
    """
    run = models.ForeignKey(
        PayrollRun, on_delete=models.CASCADE, related_name='comparisons',
    )
    source_label = models.CharField(
        max_length=64,
        help_text='Human-readable source name e.g. "ValueFrame", "Sympa".',
    )
    source_profile = models.CharField(
        max_length=32, default='auto',
        help_text='Parser profile key from catalog.COMPARISON_PROFILES.',
    )
    source_filename = models.CharField(max_length=255, blank=True, default='')

    # Resolved {canonical_field: external_header_string} chosen by the parser.
    column_mapping = models.JSONField(default=dict, blank=True)

    # Aggregates: counts + per-field totals + per-status counts.
    summary = models.JSONField(default=dict, blank=True)

    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL, related_name='payroll_comparisons',
    )
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'payroll_engine_comparison'
        verbose_name = 'Payroll Comparison'
        ordering = ('-created_at',)
        indexes = [
            models.Index(fields=['run', '-created_at']),
        ]

    def __str__(self) -> str:
        return f'Cmp {self.run.cycle_code} ← {self.source_label} ({self.created_at:%Y-%m-%d})'


class PayrollComparisonRow(models.Model):
    """One row per matched/unmatched employee in a comparison."""

    STATUS_CHOICES = [
        (catalog.ComparisonStatus.MATCH,         'Match'),
        (catalog.ComparisonStatus.VARIANCE,      'Variance'),
        (catalog.ComparisonStatus.EXTERNAL_ONLY, 'External-only'),
        (catalog.ComparisonStatus.PAYROLL_ONLY,  'Missing from external'),
    ]

    comparison = models.ForeignKey(
        PayrollComparison, on_delete=models.CASCADE, related_name='rows',
    )
    payroll_employee = models.ForeignKey(
        'hr_core.EmployeeMaster', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )

    # Echoes from the external row (kept even when matched, for traceability).
    external_employee_no = models.CharField(max_length=64, blank=True, default='')
    external_name = models.CharField(max_length=255, blank=True, default='')

    # 'employee_no', 'name', 'fuzzy:0.92', or '' when status is *_only.
    matched_by = models.CharField(max_length=32, blank=True, default='')

    our_values = models.JSONField(default=dict, blank=True)
    external_values = models.JSONField(default=dict, blank=True)
    # [{field, our, external, diff, pct, severity, recommendation}]
    variances = models.JSONField(default=list, blank=True)

    status = models.CharField(
        max_length=32, choices=STATUS_CHOICES,
        default=catalog.ComparisonStatus.MATCH, db_index=True,
    )

    class Meta:
        db_table = 'payroll_engine_comparison_row'
        verbose_name = 'Payroll Comparison Row'
        ordering = ('status', 'external_name')
        indexes = [
            models.Index(fields=['comparison', 'status']),
        ]

    def __str__(self) -> str:
        who = self.external_name or self.external_employee_no or 'unknown'
        return f'{who} [{self.status}]'


class PayrollComplianceCheck(models.Model):
    STATUS_CHOICES = [('passed', 'Passed'), ('warning', 'Passed with Warnings'), ('failed', 'Failed')]
    run = models.ForeignKey(PayrollRun, on_delete=models.CASCADE, related_name='compliance_checks')
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, db_index=True)
    jurisdiction = models.CharField(max_length=8, default='AE')
    ruleset_version = models.CharField(max_length=32, default='AE-2026.1')
    findings = models.JSONField(default=list)
    error_count = models.PositiveIntegerField(default=0)
    warning_count = models.PositiveIntegerField(default=0)
    checked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    checked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'payroll_engine_compliance_check'
        ordering = ['-checked_at']


class PayrollPaymentBatch(models.Model):
    TYPE_CHOICES = [('wps', 'UAE WPS SIF'), ('bank', 'Bank Transfer')]
    STATUS_CHOICES = [('draft', 'Draft'), ('validated', 'Validated'), ('exported', 'Exported'), ('submitted', 'Submitted'), ('accepted', 'Accepted'), ('rejected', 'Rejected')]
    run = models.ForeignKey(PayrollRun, on_delete=models.PROTECT, related_name='payment_batches')
    batch_type = models.CharField(max_length=12, choices=TYPE_CHOICES)
    reference = models.CharField(max_length=50, unique=True, db_index=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='draft', db_index=True)
    record_count = models.PositiveIntegerField(default=0)
    total_amount = models.DecimalField(max_digits=16, decimal_places=2, default=ZERO)
    currency = models.CharField(max_length=3, default='AED')
    records = models.JSONField(default=list)
    validation_errors = models.JSONField(default=list)
    file_hash = models.CharField(max_length=64, blank=True)
    bank_response = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'payroll_engine_payment_batch'
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(fields=['run', 'batch_type'], name='uq_payroll_payment_run_type')]


class PayrollAccountingExport(models.Model):
    SYSTEM_CHOICES = [('generic', 'Generic CSV'), ('dynamics', 'Microsoft Dynamics'), ('sap', 'SAP'), ('oracle', 'Oracle')]
    STATUS_CHOICES = [('generated', 'Generated'), ('exported', 'Exported'), ('posted', 'Posted'), ('failed', 'Failed')]
    run = models.ForeignKey(PayrollRun, on_delete=models.PROTECT, related_name='accounting_exports')
    target_system = models.CharField(max_length=16, choices=SYSTEM_CHOICES, default='generic')
    reference = models.CharField(max_length=50, unique=True, db_index=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default='generated')
    journal_date = models.DateField(default=timezone.localdate)
    entries = models.JSONField(default=list)
    total_debit = models.DecimalField(max_digits=16, decimal_places=2, default=ZERO)
    total_credit = models.DecimalField(max_digits=16, decimal_places=2, default=ZERO)
    external_reference = models.CharField(max_length=120, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    created_at = models.DateTimeField(auto_now_add=True)
    posted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'payroll_engine_accounting_export'
        ordering = ['-created_at']


class PayrollCompanyCost(models.Model):
    """A cost the company pays for a person. Used only in the company costs report, never on a payslip."""
    TYPE_CHOICES = [('medical', 'Medical insurance'), ('visa', 'Visa'), ('permit', 'Work permit')]
    employee = models.ForeignKey('hr_core.EmployeeMaster', on_delete=models.CASCADE, related_name='payroll_company_costs')
    cost_type = models.CharField(max_length=16, choices=TYPE_CHOICES)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    start_date = models.DateField()
    end_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        db_table = 'payroll_engine_company_cost'
        ordering = ['-start_date', '-pk']
        indexes = [models.Index(fields=['start_date', 'end_date'], name='ix_payroll_cost_period')]


class CompensationRecord(models.Model):
    """One entry in a person's pay history: an increment, a promotion, a bonus or a direct edit.

    Entries are never edited or deleted. A mistake is cancelled, and the cancelled entry stays.
    services.compensation holds the rules.
    """
    KIND_CHOICES = [('increment', 'Salary increment'), ('promotion', 'Promotion with increment'),
                    ('bonus', 'Bonus'), ('correction', 'Direct change')]
    STATUS_CHOICES = [('scheduled', 'Scheduled'), ('applied', 'Applied'), ('cancelled', 'Cancelled')]

    reference = models.UUIDField(unique=True, help_text='Sent by the form, so a repeated save is recorded once.')
    employee = models.ForeignKey('hr_core.EmployeeMaster', on_delete=models.PROTECT, related_name='compensation_records')
    kind = models.CharField(max_length=16, choices=KIND_CHOICES)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, db_index=True)
    effective_date = models.DateField(help_text='Date the new salary counts from, or the date of the bonus.')
    payroll_from = models.DateField(null=True, blank=True, help_text='First payroll month that uses the new salary.')
    previous = models.JSONField(default=dict, blank=True, help_text='Salary, position and grade before the change.')
    new = models.JSONField(default=dict, blank=True, help_text='Salary, position and grade after the change.')

    bonus_type = models.CharField(max_length=32, blank=True, default='')
    amount = models.DecimalField(max_digits=12, decimal_places=2, default=ZERO,
                                 help_text='Bonus, or the salary difference for the time before payroll_from.')
    calculation = models.JSONField(default=list, blank=True, help_text='How the amount was worked out.')
    paid_outside = models.BooleanField(default=False, help_text='The amount is not paid through RADAI payroll.')
    adjustment = models.OneToOneField(PayrollAdjustment, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name='compensation_record')

    reason = models.TextField(blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    applied_at = models.DateTimeField(null=True, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    cancel_reason = models.TextField(blank=True, default='')

    class Meta:
        db_table = 'payroll_engine_compensation_record'
        ordering = ['-effective_date', '-pk']
        indexes = [models.Index(fields=['employee', 'status'], name='ix_compensation_person')]


class WorkFromHomePeriod(models.Model):
    """Dates on which a person works from home and is paid basic salary only.

    The saved salary is not changed. services.work_from_home holds the rules.
    """
    reference = models.UUIDField(unique=True, help_text='Sent by the form, so a repeated save is recorded once.')
    employee = models.ForeignKey('hr_core.EmployeeMaster', on_delete=models.PROTECT, related_name='work_from_home_periods')
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True, help_text='Last day at home. Empty while it continues.')
    note = models.CharField(max_length=500, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    ended_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancelled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        db_table = 'payroll_engine_work_from_home'
        ordering = ['-start_date', '-pk']
        indexes = [models.Index(fields=['start_date', 'end_date'], name='ix_payroll_wfh_period')]
