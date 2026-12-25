"""Internal bid kick-off meeting (KOM) of an opportunity: agenda, minutes and approved decisions.

One draft at a time per opportunity; approving a draft freezes it as a numbered revision. Approved
decisions are company facts the Technical Proposal build may use (RADAI_PROPOSAL_RULES §1, §7).
"""
import uuid

from django.conf import settings
from django.db import models


class BidKickOffMeeting(models.Model):
    STATUS_CHOICES = [('draft', 'Draft'), ('approved', 'Approved'), ('superseded', 'Superseded')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    opportunity = models.ForeignKey('sales.Deal', on_delete=models.PROTECT, related_name='kick_off_meetings')
    revision = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    row_version = models.PositiveIntegerField(default=1)
    meeting_at = models.DateTimeField(null=True, blank=True)
    location = models.CharField(max_length=200, blank=True)
    attendees = models.JSONField(default=list, blank=True)
    agenda = models.JSONField(default=list, blank=True)
    decisions = models.JSONField(default=list, blank=True)
    agenda_basis = models.JSONField(default=dict, blank=True)
    # Tender-derived registers (discipline breakdown, deliverables, requirements), rebuilt with the agenda.
    registers = models.JSONField(default=dict, blank=True)
    # Bid-team entries: compliance status by requirement id, clarification questions, bid actions.
    compliance = models.JSONField(default=dict, blank=True)
    clarifications = models.JSONField(default=list, blank=True)
    actions = models.JSONField(default=list, blank=True)
    minutes_file = models.JSONField(default=dict, blank=True)
    deck_file = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                    related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = 'sales_bid_kick_off_meeting'
        ordering = ['-revision']
        constraints = [
            models.UniqueConstraint(fields=['opportunity', 'revision'], name='sales_kom_revision_uq'),
            models.UniqueConstraint(fields=['opportunity'], condition=models.Q(status='draft'),
                                    name='sales_kom_one_draft_uq'),
        ]

    def save(self, *args, **kwargs):
        # An approved revision is frozen; only its own supersession, or a presentation generated from its
        # frozen content, may be recorded.
        if not self._state.adding:
            stored = type(self).objects.filter(pk=self.pk).values_list('status', flat=True).first()
            fields = set(kwargs.get('update_fields') or ())
            if stored in ('approved', 'superseded') and not (
                    (stored == 'approved' and self.status == 'superseded' and fields <= {'status', 'updated_at'})
                    or (stored == self.status == 'approved' and fields and fields <= {'deck_file', 'updated_at'})):
                raise ValueError('An approved kick-off meeting is immutable; start a new revision.')
        return super().save(*args, **kwargs)
