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


class CompanyCapability(models.Model):
    """One approved statement of what Rejlers delivers, and how (Capability Register).

    A capability is stated once, with its basis (an approved library document and/or a written
    reason), and approved by an authorised person. Opportunity Analysis uses approved, in-date
    entries to classify tender requirements; it never changes the bid recommendation by itself.
    """
    STATUS_CHOICES = CompanyEvidenceDocument.STATUS_CHOICES
    DELIVERY_CHOICES = [('in_house', 'In-house'), ('partner', 'With partner'),
                        ('subcontract_only', 'Subcontract only'), ('not_offered', 'Not offered')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=200)
    terms = models.JSONField(default=list, blank=True)        # other wordings of the same capability
    delivery = models.CharField(max_length=20, choices=DELIVERY_CHOICES)
    partner_name = models.CharField(max_length=200, blank=True)
    source_document = models.ForeignKey(CompanyEvidenceDocument, null=True, blank=True, on_delete=models.PROTECT,
                                        related_name='capabilities')
    basis = models.TextField(blank=True)                      # written reason, when no document says it
    valid_until = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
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
        db_table = 'sales_company_capability'
        ordering = ['name', '-created_at']

    def __str__(self):
        return f'{self.name} ({self.get_delivery_display()}, {self.status})'


class CommercialCriterion(models.Model):
    """One version of an approved company commercial limit (confidential).

    Opportunity Analysis compares the tender's stated terms with the approved version of each
    criterion: within, outside or unknown. An outside term is a concern for Sales Manager review,
    never an automatic NO-GO. Approving a new version retires the previous one. The limit values
    are shown only to users of the `sales_commercial_criteria` service.
    """
    STATUS_CHOICES = CompanyEvidenceDocument.STATUS_CHOICES
    CRITERION_CHOICES = [('contract_type', 'Accepted contract types'),
                         ('payment_period', 'Maximum payment period (days)'),
                         ('delay_penalty_cap', 'Maximum delay-penalty cap (%)'),
                         ('retention', 'Maximum retention (%)')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    criterion = models.CharField(max_length=30, choices=CRITERION_CHOICES)
    version = models.PositiveIntegerField(default=1)
    accepted_values = models.JSONField(default=list, blank=True)    # contract types only
    limit_value = models.DecimalField(max_digits=7, decimal_places=2, null=True, blank=True)
    basis = models.TextField()                                      # why this limit; who set it
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft', db_index=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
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
        db_table = 'sales_commercial_criterion'
        ordering = ['criterion', '-version']
        constraints = [
            models.UniqueConstraint(fields=['criterion', 'version'], name='sales_commercial_criterion_version_uq'),
            models.UniqueConstraint(fields=['criterion'], condition=Q(status='approved'),
                                    name='sales_commercial_criterion_one_approved'),
            models.UniqueConstraint(fields=['criterion'], condition=Q(status='draft'),
                                    name='sales_commercial_criterion_one_draft'),
        ]

    def __str__(self):
        return f'{self.get_criterion_display()} v{self.version} ({self.status})'
