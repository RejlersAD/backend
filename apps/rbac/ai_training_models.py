"""RADAI training completions: one current confirmation per employee."""
import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class RadaiTrainingCompletion(models.Model):
    """Corrections void a record with a reason; rows are never deleted."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    employee = models.ForeignKey('hr_core.EmployeeMaster', on_delete=models.PROTECT, related_name='radai_training')
    completed_on = models.DateField()
    evidence = models.CharField(max_length=500)
    recorded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='radai_training_recorded')
    recorded_at = models.DateTimeField(default=timezone.now)
    voided_at = models.DateTimeField(null=True, blank=True)
    voided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='radai_training_voided')
    void_reason = models.CharField(max_length=500, blank=True)

    class Meta:
        db_table = 'radai_training_completion'
        ordering = ['-completed_on', 'id']
        constraints = [models.UniqueConstraint(fields=['employee'], condition=models.Q(voided_at__isnull=True),
                                               name='unique_current_radai_training')]
