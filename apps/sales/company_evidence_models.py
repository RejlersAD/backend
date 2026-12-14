"""Company Evidence Library (DEC-TP-003): company documents approved once and reused by every proposal."""
import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


class CompanyEvidenceDocument(models.Model):
    """One version of a company-level evidence document.

    Versions of one document share `series`. Only an approved version is provisioned into
    Technical Proposal folders; approving a new version retires the previous one. The file bytes
    live in the immutable supporting-document store (`proposal_supporting_documents.blob_name`).
    """
    STATUS_CHOICES = [('draft', 'Draft'), ('approved', 'Approved'), ('retired', 'Retired')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    series = models.UUIDField(default=uuid.uuid4, db_index=True)
    version = models.PositiveIntegerField(default=1)
    category = models.CharField(max_length=40)
    title = models.CharField(max_length=200)
    file_name = models.CharField(max_length=255)
    sha256 = models.CharField(max_length=64)
    size = models.PositiveBigIntegerField()
    pages = models.PositiveIntegerField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    valid_from = models.DateField(null=True, blank=True)
    valid_until = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='+')
    approved_at = models.DateTimeField(null=True, blank=True)
    retired_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                   related_name='+')
    retired_at = models.DateTimeField(null=True, blank=True)
    retire_reason = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['category', 'title', '-version']
        constraints = [
            models.UniqueConstraint(fields=['series', 'version'], name='sales_company_evidence_version_uq'),
            models.UniqueConstraint(fields=['series'], condition=Q(status='approved'),
                                    name='sales_company_evidence_one_approved'),
            models.UniqueConstraint(fields=['series'], condition=Q(status='draft'),
                                    name='sales_company_evidence_one_draft'),
        ]

    def __str__(self):
        return f'{self.title} v{self.version} ({self.status})'
