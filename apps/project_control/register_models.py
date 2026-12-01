"""Engineering deliverables register: the R:\\Projects\\RADAI "Deliverables Register" kept live in RADAI.

One row per deliverable (Doc ID) of an enterprise project, with its Needs / Feeds into, planned dates, revision,
status and responsible person. Progress follows the register workbook exactly (instruction.md section 5.2):
earned % comes from the status, planned progress is the weight of deliverables whose Planned Finish has passed,
and SPI = actual / planned.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.core.project_models import Project

STATUS_CHOICES = [
    ('not_started', 'Not Started'), ('in_progress', 'In Progress'), ('idc', 'IDC'), ('ifr', 'IFR'), ('ifa', 'IFA'),
    ('ifc', 'IFC'), ('afc', 'AFC'), ('as_built', 'As-built'), ('on_hold', 'On Hold'), ('na', 'N/A'), ('void', 'Void'),
]
# Earned % per status, from the register's Lists sheet. N/A and Void rows are out of scope and carry no weight.
EARNED = {'not_started': 0, 'in_progress': 0.1, 'idc': 0.4, 'ifr': 0.7, 'ifa': 0.7, 'ifc': 1, 'afc': 1,
          'as_built': 1, 'on_hold': 0}
ISSUED = ('ifr', 'ifa', 'ifc', 'afc', 'as_built')   # issued outside the discipline: successors may start
COMPLETE = ('ifc', 'afc', 'as_built')
OUT_OF_SCOPE = ('na', 'void')


class EngineeringRegisterInfo(models.Model):
    """Register-level facts from the workbook's Project Info sheet."""
    project = models.OneToOneField(Project, on_delete=models.CASCADE, related_name='engineering_register')
    kom_date = models.DateField(null=True, blank=True, help_text='Kick-off meeting date; durations count from it.')
    project_manager = models.CharField(max_length=160, blank=True)
    source = models.CharField(max_length=20, default='standard', help_text='standard | import')
    source_file = models.CharField(max_length=255, blank=True)
    imported_at = models.DateTimeField(null=True, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'project_control_engineering_register_info'


class EngineeringDeliverable(BaseModel):
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='engineering_deliverables')
    doc_id = models.CharField(max_length=20)
    discipline = models.CharField(max_length=40)
    title = models.CharField(max_length=255)
    needs = models.JSONField(default=list, blank=True, help_text='Predecessor Doc IDs')
    feeds_into = models.JSONField(default=list, blank=True, help_text='Successor Doc IDs')
    interfaces = models.JSONField(default=list, blank=True, help_text='Disciplines it interfaces with')
    planned_start = models.DateField(null=True, blank=True)
    planned_finish = models.DateField(null=True, blank=True)
    actual_issue = models.DateField(null=True, blank=True)
    rev = models.CharField(max_length=10, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='not_started')
    responsible = models.CharField(max_length=160, blank=True)
    weight = models.DecimalField(max_digits=9, decimal_places=6, default=0, help_text='Fraction of the project (0-1)')
    remarks = models.TextField(blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name='+')

    class Meta:
        db_table = 'project_control_engineering_deliverables'
        ordering = ['project_id', 'doc_id']
        constraints = [models.UniqueConstraint(fields=['project', 'doc_id'], condition=Q(is_deleted=False),
                                               name='uniq_live_engineering_deliverable')]
        indexes = [models.Index(fields=['project', 'status'])]

    def __str__(self):
        return f'{self.project_id} {self.doc_id}'
