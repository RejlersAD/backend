"""Tender-to-Planning setup jobs and bid plan snapshots (DEC-TP-002 Phase 2)."""
import uuid

from django.conf import settings
from django.db import models


class PlanningSetupJob(models.Model):
    """Set up the opportunity's Planning project from one tender scope (one job per scope).

    Committed with the scope and claimed by a worker with a lease. It creates and connects the
    Planning project with the requester's own permissions and copies the primary tender files in
    for parsing; Planning's Analyze/Generate stays with the planner.
    """
    STATUS_CHOICES = [
        ('queued', 'Queued'), ('running', 'Running'), ('succeeded', 'Succeeded'),
        ('skipped', 'Skipped'), ('failed', 'Failed'),
    ]
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quote = models.ForeignKey('sales.Quote', on_delete=models.CASCADE, related_name='planning_setup_jobs')
    tender_scope = models.OneToOneField('sales.QuoteTenderScope', on_delete=models.CASCADE,
                                        related_name='planning_setup_job')
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                     related_name='planning_setup_jobs')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='queued', db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    error_code = models.CharField(max_length=60, blank=True)
    summary = models.JSONField(default=dict)
    lease_token = models.UUIDField(null=True, blank=True)
    lease_until = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']


class QuoteBidPlanSnapshot(models.Model):
    """Immutable record of the connected plan as it stood when a proposal was submitted (BL0-BID).

    Kept on the Sales side: it is not a Planning baseline, so Planning's governed baselines,
    version locks and variance comparisons are unaffected.
    """
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    quote = models.ForeignKey('sales.Quote', on_delete=models.CASCADE, related_name='bid_plan_snapshots')
    name = models.CharField(max_length=40, default='BL0-BID')
    submitted_version_hash = models.CharField(max_length=64)
    planning_project_id = models.UUIDField()
    schedule_version_id = models.UUIDField()
    schedule_version_number = models.PositiveIntegerField()
    tender_scope = models.ForeignKey('sales.QuoteTenderScope', null=True, blank=True, on_delete=models.SET_NULL,
                                     related_name='+')
    snapshot = models.JSONField()
    snapshot_sha256 = models.CharField(max_length=64)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [
            models.UniqueConstraint(fields=['quote', 'submitted_version_hash'], name='sales_bid_plan_snapshot_uq'),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('A bid plan snapshot is immutable.')
        return super().save(*args, **kwargs)
