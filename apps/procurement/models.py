"""
Procurement Management Models
Smart data models for procurement tracking, vendor management, and purchasing workflows
"""

from django.db import models
from django.contrib.auth import get_user_model
from django.utils import timezone
from apps.core.models import TimeStampedModel
import uuid
import hashlib
import json

# Import master database tables for project-based procurement
from .models_master import (
    Project, Budget, CostCenter,
    ProjectStatus, ProjectType, BudgetCategory
)

__all__ = [
    'Vendor', 'PurchaseRequisition', 'PurchaseOrder', 'Receipt', 'PODocument',
    'Project', 'Budget', 'CostCenter', 'ProjectRelationshipResolution',
    'ProcurementReportingSnapshot', 'ProcurementCalculationAudit',  # Master tables
]

User = get_user_model()

VAT_BASIS_CHOICES = [
    ('unconfirmed', 'VAT treatment not confirmed'),
    ('exclusive', 'Add 5% VAT to entered prices'),
    ('inclusive', 'Entered prices include 5% VAT'),
    ('none', 'No VAT applies'),
]


# Soft-coded configuration for procurement categories - Oil & Gas Industry
PROCUREMENT_CATEGORIES = {
    # Core Equipment
    'rotating_equipment': {'name': 'Rotating Equipment (Pumps, Compressors)', 'icon': 'CogIcon', 'color': 'blue', 'standards': ['API 610', 'API 617', 'ASME']},
    'static_equipment': {'name': 'Static Equipment (Vessels, Tanks)', 'icon': 'CubeIcon', 'color': 'indigo', 'standards': ['ASME VIII', 'API 650', 'API 620']},
    'instrumentation': {'name': 'Instrumentation & Control', 'icon': 'CircuitBoardIcon', 'color': 'purple', 'standards': ['ISA', 'IEC 61511']},
    'valves_fittings': {'name': 'Valves & Fittings', 'icon': 'AdjustmentsIcon', 'color': 'cyan', 'standards': ['API 6D', 'ASME B16.5', 'ASME B16.34']},
    
    # Materials & Spares
    'piping_materials': {'name': 'Piping & Pipeline Materials', 'icon': 'ArrowsRightLeftIcon', 'color': 'green', 'standards': ['ASME B31.3', 'API 5L']},
    'electrical_materials': {'name': 'Electrical Materials', 'icon': 'BoltIcon', 'color': 'amber', 'standards': ['IEC', 'IEEE', 'NEC']},
    'spare_parts': {'name': 'Spare Parts & Components', 'icon': 'WrenchScrewdriverIcon', 'color': 'orange', 'standards': ['OEM Specs']},
    'chemicals': {'name': 'Chemicals & Additives', 'icon': 'BeakerIcon', 'color': 'red', 'standards': ['MSDS', 'API']},
    
    # Services
    'maintenance_services': {'name': 'Maintenance & Repair Services', 'icon': 'WrenchIcon', 'color': 'purple', 'standards': ['ISO 55000']},
    'inspection_testing': {'name': 'Inspection & Testing Services', 'icon': 'MagnifyingGlassIcon', 'color': 'blue', 'standards': ['ASNT', 'API 570', 'API 510']},
    'engineering_services': {'name': 'Engineering & Consulting', 'icon': 'AcademicCapIcon', 'color': 'indigo', 'standards': ['ISO 9001']},
    
    # Others
    'safety_equipment': {'name': 'Safety & PPE', 'icon': 'ShieldCheckIcon', 'color': 'green', 'standards': ['OSHA', 'ANSI']},
    'consumables': {'name': 'Consumables & Supplies', 'icon': 'ShoppingCartIcon', 'color': 'yellow', 'standards': []},
    'software_licenses': {'name': 'Software & Licenses', 'icon': 'ComputerDesktopIcon', 'color': 'teal', 'standards': []},
    'other': {'name': 'Other', 'icon': 'EllipsisHorizontalIcon', 'color': 'gray', 'standards': []},
}

# Material certifications required for oil & gas
MATERIAL_CERTIFICATIONS = {
    'mtc': 'Material Test Certificate (3.1)',
    'mtr': 'Material Test Report',
    'coc': 'Certificate of Conformance',
    'mds': 'Material Data Sheet',
    'msds': 'Material Safety Data Sheet',
    'pqr': 'Procedure Qualification Record',
    'wps': 'Welding Procedure Specification',
    'ndt': 'Non-Destructive Testing Report',
    'hydro': 'Hydrostatic Test Certificate',
    'pmi': 'Positive Material Identification',
}

# Quality standards for oil & gas procurement
QUALITY_STANDARDS = {
    'api': 'American Petroleum Institute',
    'asme': 'ASME Boiler & Pressure Vessel Code',
    'astm': 'ASTM International Standards',
    'iso': 'ISO Quality Standards',
    'nace': 'NACE International (Corrosion)',
    'ansi': 'American National Standards Institute',
    'iec': 'International Electrotechnical Commission',
    'ieee': 'Institute of Electrical and Electronics Engineers',
}


class Vendor(TimeStampedModel):
    """
    Vendor/Supplier master data
    """
    
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('inactive', 'Inactive'),
        ('blacklisted', 'Blacklisted'),
    ]
    
    RATING_CHOICES = [
        (5, 'Excellent'),
        (4, 'Good'),
        (3, 'Average'),
        (2, 'Below Average'),
        (1, 'Poor'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    vendor_code = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=300)
    logo = models.ImageField(upload_to='procurement/vendors/logos/', blank=True, null=True)
    logo_url = models.URLField(max_length=1000, blank=True)
    business_type = models.CharField(max_length=100, blank=True)
    specialization = models.CharField(max_length=300, blank=True)
    website = models.URLField(max_length=1000, blank=True)
    city = models.CharField(max_length=150, blank=True)
    contact_person = models.CharField(max_length=200, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=50, blank=True)
    address = models.TextField(blank=True)
    country = models.CharField(max_length=100, blank=True)
    
    # Financial
    tax_id = models.CharField(max_length=100, blank=True)
    trade_license_number = models.CharField(max_length=100, blank=True, help_text="Trade License Number")
    vat_number = models.CharField(max_length=100, blank=True, help_text="VAT Registration Number")
    payment_terms = models.CharField(max_length=200, blank=True)
    credit_limit = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    
    # Performance
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    rating = models.IntegerField(choices=RATING_CHOICES, null=True, blank=True)
    performance_notes = models.TextField(blank=True)
    
    # Categories handled
    categories = models.JSONField(default=list, blank=True)  # List of category codes
    
    # Oil & Gas Industry Specific Fields
    certifications = models.JSONField(default=list, blank=True)  # ISO, API, ASME certifications
    quality_standards = models.JSONField(default=list, blank=True)  # API, ASME, ASTM compliance
    approved_materials = models.JSONField(default=list, blank=True)  # Approved material grades
    inspection_authority = models.CharField(max_length=200, blank=True)  # Third-party inspection agency
    
    # HSE Compliance
    hse_rating = models.CharField(max_length=50, blank=True)  # Health, Safety, Environment rating
    safety_certifications = models.JSONField(default=list, blank=True)  # OSHA, ISO 45001, etc.
    last_audit_date = models.DateField(null=True, blank=True)
    audit_status = models.CharField(max_length=50, blank=True)  # Passed, Failed, Pending
    
    # ICV (In-Country Value) - Mandatory for Abu Dhabi Market
    icv_percentage = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True, help_text="In-Country Value percentage (0-100)")
    icv_certificate = models.CharField(max_length=100, blank=True, help_text="ICV Certificate Number")
    icv_expiry_date = models.DateField(null=True, blank=True, help_text="ICV Certificate Expiry Date")
    icv_issuing_authority = models.CharField(max_length=200, blank=True, default="ADDED", help_text="ICV Issuing Authority (e.g., ADDED)")
    is_icv_certified = models.BooleanField(default=False, help_text="ICV Certification Status")
    
    # ADNOC & Industry Compliance
    adnoc_approved = models.BooleanField(default=False, help_text="ADNOC Vendor Approval Status")
    vendor_tenure_years = models.IntegerField(null=True, blank=True, help_text="Years of business relationship with Rejlers")
    
    # Metadata
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='vendors_created')
    notes = models.TextField(blank=True)
    attachments = models.JSONField(default=list, blank=True)
    
    class Meta:
        db_table = 'procurement_vendors'
        ordering = ['name']
        indexes = [
            models.Index(fields=['vendor_code']),
            models.Index(fields=['status']),
            models.Index(fields=['rating']),
        ]
    
    def __str__(self):
        return f"{self.vendor_code} - {self.name}"


class PurchaseRequisition(TimeStampedModel):
    """
    Purchase Requisition (PR) - Internal request for procurement
    
    Aligned with RAD-OM-PRC-0001 FRM -1 Rev 0 template
    Total 23 fields extracted from company standard template
    """
    
    TYPE_CHOICES = [
        ('general', 'General'),
        ('project', 'Project'),
    ]
    
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('submitted', 'Submitted'),
        ('in_review', 'In Review'),
        ('approved', 'Approved'),
        ('rejected', 'Rejected'),
        ('cancelled', 'Cancelled'),
        ('converted', 'Converted to PO'),
    ]
    
    PRIORITY_CHOICES = [
        ('urgent', 'Urgent - Same Day Review'),
        ('high', 'High - 1 Day Review'),
        ('normal', 'Normal - 2 Days Review'),
        ('low', 'Low'),
    ]
    
    APPROVAL_STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('approved', 'Approved'),
        ('not_approved', 'Not Approved'),
    ]
    
    # === HEADER SECTION (Fields 1-3) ===
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enterprise_project = models.ForeignKey(
        'core.Project',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='purchase_requisitions',
        help_text='Canonical project when this requisition resolves to exactly one enterprise project.',
    )
    pr_number = models.CharField(max_length=50, unique=True, db_index=True, help_text='Manually assigned PR number (system validates for duplicates). Feedback: PR Number to be Manual enter with duplicate alert')
    issued_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='prs_issued', help_text='Person who issued the PR')
    issued_date = models.DateField(null=True, blank=True, help_text='Date when PR was issued')
    
    # === PRIORITY AND REVIEW DEADLINE (Feedback: Priority levels with review cycles) ===
    priority = models.CharField(
        max_length=20,
        choices=PRIORITY_CHOICES,
        default='normal',
        help_text='Priority level determining review cycle: Normal=2 days, High=1 day, Urgent=same day'
    )
    review_due_at = models.DateTimeField(
        blank=True,
        null=True,
        help_text='Submission review deadline derived from priority (urgent=same day, high=1 day, normal=2 days).'
    )
    
    # === SUPPLIER SECTION (Fields 4-5) ===
    supplier_name = models.CharField(max_length=300, blank=True, help_text='Preferred supplier name (e.g., Velimor Middle East Consultancy LLC)')
    supplier_business_id = models.CharField(max_length=100, blank=True, help_text='Supplier Business ID No (e.g., CN-3362215)')
    
    # === VENDOR INTEGRATION (Smart linking to Vendor Master Database) ===
    vendor = models.ForeignKey(
        'Vendor',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='purchase_requisitions',
        help_text='Linked vendor from vendor master database (auto-populated from supplier_name or manual selection)'
    )
    vendor_selection_reason = models.TextField(blank=True, help_text='Reason for selecting this vendor (AI recommendation or manual)')
    ai_vendor_recommendations = models.JSONField(
        default=list,
        blank=True,
        help_text='AI-generated vendor recommendations based on historical data: [{"vendor_id": "uuid", "vendor_name": "...", "score": 0.95, "reason": "High performance in similar projects", "past_orders": 15, "avg_rating": 4.8}]'
    )
    
    # === PROJECT/PRODUCT SECTION (Fields 6-7) ===
    product_service = models.TextField(blank=True, help_text='Product or Service being purchased')
    project_department = models.TextField(blank=True, help_text='Project name and department details')
    
    # === DESCRIPTION SECTION (Field 8) ===
    description_reason = models.TextField(blank=True, help_text='Description and Reason for Purchase')
    
    # === PREFERRED SUPPLIER SECTION (Field 9) ===
    preferred_supplier_if_any = models.CharField(max_length=300, blank=True, help_text='Preferred Supplier (if any)')
    
    # === PRICING SECTION (Fields 10-13) ===
    price_description = models.TextField(blank=True, help_text='Item/Service description for pricing (Feedback: Renamed to Purchase Description)')
    total_price = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True, help_text='Total Price (e.g., USD 4,000.00)')
    currency = models.CharField(max_length=3, default='USD', help_text='Currency code (USD, AED, EUR, etc.)')
    price_remarks = models.TextField(blank=True, help_text='Negotiation remarks: outcome, savings, commercial clarifications, or final terms (Feedback: Renamed from Discount %)')
    net_total_excl_vat = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True, help_text='Net Total, excluding VAT')
    vat_basis = models.CharField(max_length=16, choices=VAT_BASIS_CHOICES, default='unconfirmed')
    
    # === ADVANCED PRICE REMARKS DATA (Dynamic) ===
    price_remarks_data = models.JSONField(
        default=dict,
        blank=True,
        help_text='Advanced pricing data: {"budget_allocation": "HSE", "cost_center": "CC-001", "payment_terms": "Net 45", "discount_percentage": 10, "discount_amount": 400, "comparative_prices": [{"vendor": "Vendor A", "price": 4200}, ...], "price_history": [...]}'
    )
    
    # === ENHANCED VENDOR SELECTION (Feedback: Multiple vendor selection with ICV) ===
    selected_vendors = models.JSONField(
        default=list,
        blank=True,
        help_text='Vendor shortlist captured from the vendor master, including ICV details. Format: [{"vendor_id": "uuid", "vendor_name": "...", "icv_value": 0.75, "icv_validity": "2025-12-31"}]'
    )
    single_source_justification = models.TextField(
        blank=True,
        help_text='Required justification when only one vendor is shortlisted (Feedback: Single source justification to be provided)'
    )
    
    # === PROJECT DETAILS (Feedback: Multiple project selection) ===
    project_details = models.JSONField(
        default=list,
        blank=True,
        help_text='One or more linked project/department selections. Format: [{"project_id": "...", "project_name": "...", "department": "...", "type": "project|internal"}]'
    )
    
    # === MANAGEMENT APPROVAL (Feedback: For PR Value above AED 100k) ===
    management_approval = models.BooleanField(
        blank=True,
        null=True,
        help_text='Management approval confirmation; mandatory for AED-equivalent values above 100,000.'
    )
    management_approval_remarks = models.TextField(
        blank=True,
        help_text='Remarks or notes regarding management approval'
    )
    management_approval_evidence = models.JSONField(
        default=list,
        blank=True,
        help_text='Evidence of management approval attachments. Format: [{"filename": "approval.pdf", "s3_url": "https://...", "uploaded_at": "..."}]'
    )
    
    # === REFERENCE SECTION (Field 14) - Enhanced with PO Applicable ===
    po_applicable = models.BooleanField(
        default=False,
        help_text='Indicates whether a Purchase Order is applicable for this requisition (Feedback: PO applicable Yes/No checkbox)'
    )
    po_number_reference = models.CharField(max_length=100, blank=True, help_text='Related PO number (e.g., RAD-PRJ-PUR-0014_JAN2025). Manual entry with conflict validation.')
    pass_through = models.BooleanField(
        default=False,
        help_text='Pass Through (PT) requisition. Shown as a PT marker beside the PR number; the stored number is unchanged.'
    )
    
    # === PURCHASE RECOMMENDATION SECTION (Field 15) - RENAMED from special_notes ===
    purchase_recommendation = models.TextField(blank=True, help_text='Purchase Recommendation (previously Special Notes)')
    
    # === DYNAMIC APPROVAL WORKFLOW ===
    # Soft-coded approval workflow allowing Project Manager to select approvers dynamically
    approval_workflow_config = models.JSONField(
        default=list,
        blank=True,
        help_text='Dynamic approval workflow: [{"step": 1, "role": "Project Manager", "user_id": "uuid", "user_name": "John Doe", "status": "pending", "approved_at": null}]'
    )
    current_approval_step = models.IntegerField(
        default=0,
        help_text='Current step in approval workflow (0 = not started, 1+ = step number)'
    )
    
    # === APPROVALS SECTION (Fields 16-21) ===
    # Project Manager (PM) Approval
    pm_name = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_pm_approved', help_text='Project Manager name')
    pm_signature = models.TextField(blank=True, help_text='PM signature image snapshot (data URL or S3 URL)')
    pm_approval_status = models.CharField(max_length=20, choices=APPROVAL_STATUS_CHOICES, default='pending', help_text='PM Approval Status')
    pm_approved_at = models.DateTimeField(null=True, blank=True, help_text='PM approval timestamp')
    
    # Engineering Manager Approval (NEW - dynamic workflow tier)
    eng_manager_name = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_eng_manager_approved', help_text='Engineering Manager name')
    eng_manager_signature = models.TextField(blank=True, help_text='Engineering Manager signature image snapshot (data URL or S3 URL)')
    eng_manager_approval_status = models.CharField(max_length=20, choices=APPROVAL_STATUS_CHOICES, default='pending', help_text='Engineering Manager Approval Status')
    eng_manager_approved_at = models.DateTimeField(null=True, blank=True, help_text='Engineering Manager approval timestamp')
    
    # Manager of Projects Approval (NEW - dynamic workflow tier)
    manager_projects_name = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_manager_projects_approved', help_text='Manager of Projects name')
    manager_projects_signature = models.TextField(blank=True, help_text='Manager of Projects signature image snapshot (data URL or S3 URL)')
    manager_projects_approval_status = models.CharField(max_length=20, choices=APPROVAL_STATUS_CHOICES, default='pending', help_text='Manager of Projects Approval Status')
    manager_projects_approved_at = models.DateTimeField(null=True, blank=True, help_text='Manager of Projects approval timestamp')
    
    # VP Operations (Vp, Op) Approval
    vp_op_name = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_vp_approved', help_text='VP Operations name')
    vp_op_signature = models.TextField(blank=True, help_text='VP signature image snapshot (data URL or S3 URL)')
    vp_op_approval_status = models.CharField(max_length=20, choices=APPROVAL_STATUS_CHOICES, default='pending', help_text='VP Approval Status')
    vp_op_approved_at = models.DateTimeField(null=True, blank=True, help_text='VP approval timestamp')
    
    # === FOOTER/METADATA (Fields 22-23) ===
    form_reference = models.CharField(max_length=100, default='RAD-OM-PRC-0001 FRM -1 Rev 0', help_text='Form template reference')
    page_number = models.CharField(max_length=20, default='Page 1 of 1', help_text='Page number')
    
    # === LEGACY FIELDS (keep for backward compatibility) ===
    requisition_type = models.CharField(max_length=20, choices=TYPE_CHOICES, default='project')
    title = models.CharField(max_length=300, blank=True, help_text='Short title (auto-generated from product_service)')
    category = models.CharField(max_length=50, blank=True)  # From PROCUREMENT_CATEGORIES
    department = models.CharField(max_length=200, blank=True)
    project = models.CharField(max_length=200, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    # priority field moved to header section with review_due_at
    required_date = models.DateField(null=True, blank=True)
    estimated_budget = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True)
    items = models.JSONField(default=list, blank=True)
    rejection_reason = models.TextField(blank=True)
    
    # === RESOLUTION REFERRAL (Feedback: Option to send to MoE/MoP for discussion after rejection) ===
    resolution_referral = models.JSONField(
        default=dict,
        blank=True,
        help_text='MoE/MoP discussion referral recorded after rejection. Format: {"referred_to": "MoE", "referred_by": "user_id", "referred_at": "...", "discussion_notes": "..."}'
    )
    
    notes = models.TextField(blank=True)
    
    # File attachments stored in S3
    attachments = models.JSONField(default=list, blank=True, help_text='List of S3 file URLs')
    # Example: [{'filename': 'quote.pdf', 's3_url': 'https://...', 'uploaded_at': '...'}]
    
    # Legacy approval fields (deprecated, use pm_* and vp_op_* instead)
    requested_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_requested_legacy')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='prs_approved_legacy')
    approved_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        db_table = 'procurement_requisitions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['pr_number']),
            models.Index(fields=['status', 'priority']),
            models.Index(fields=['requested_by', 'status']),
            models.Index(fields=['-created_at']),
            models.Index(fields=['vendor', 'status'], name='proc_pr_vend_stat_idx'),
            models.Index(fields=['current_approval_step', 'status'], name='proc_pr_appr_step_idx'),
        ]
    
    def __str__(self):
        return f"PR-{self.pr_number}: {self.title}"


class ProcurementNumberSequence(models.Model):
    """Locked counter used to allocate procurement document numbers safely."""

    document_type = models.CharField(max_length=10)
    prefix = models.CharField(max_length=10)
    year = models.PositiveIntegerField()
    last_value = models.PositiveBigIntegerField(default=0)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'procurement_number_sequences'
        constraints = [
            models.UniqueConstraint(
                fields=['document_type', 'prefix', 'year'],
                name='proc_num_seq_scope_uniq',
            ),
        ]

    def __str__(self):
        return f'{self.document_type}-{self.prefix}-{self.year}: {self.last_value}'


class PurchaseOrder(TimeStampedModel):
    """
    Purchase Order (PO) - Official order to vendor
    Enhanced with comprehensive Oil & Gas procurement fields
    """
    
    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('sent', 'Sent to Vendor'),
        ('acknowledged', 'Acknowledged by Vendor'),
        ('in_progress', 'In Progress'),
        ('partially_received', 'Partially Received'),
        ('completed', 'Completed'),
        ('cancelled', 'Cancelled'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    enterprise_project = models.ForeignKey(
        'core.Project',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='purchase_orders',
        help_text='Authoritative enterprise Project for cross-department cost reporting.',
    )
    po_number = models.CharField(max_length=50, unique=True, db_index=True)
    pr_reference = models.ForeignKey(PurchaseRequisition, on_delete=models.SET_NULL, null=True, blank=True, related_name='purchase_orders')
    
    # PR/Requisition Details (soft-coded extraction fields)
    pr_requester_name = models.CharField(max_length=200, blank=True, help_text='Name of person who requested the PR')
    
    # Vendor info
    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name='purchase_orders')
    
    # ═══ SELLER/VENDOR CONTACT DETAILS (Template Section: Seller) ═══
    seller_reference = models.CharField(max_length=300, blank=True, help_text='Attn: Contact person at vendor (e.g., Mr. Abdul Muneem)')
    quote_ref = models.CharField(max_length=300, blank=True, help_text='Quote reference (e.g., E-mail dt 27.12.2024)')
    seller_license_no = models.CharField(max_length=100, blank=True, help_text='Seller business license/CN number (e.g., CN-3362215)')
    
    # ═══ BUYER/INVOICING CONTACT DETAILS (Template Section: Invoicing Address) ═══
    invoicing_attn = models.CharField(max_length=300, blank=True, help_text='Invoice recipient (e.g., Attn. Mr. Aneef Thadikkarantavida)')
    invoicing_emails = models.JSONField(default=list, blank=True, help_text='Email addresses for invoice submission')
    # Example: ['aneef@rejlers.ae', 'uae.procurement@rejlers.ae', 'richa@rejlers.ae']
    company_fax = models.CharField(max_length=50, blank=True, help_text='Company fax number')
    
    # ═══ BUYER REFERENCE CONTACTS (Template Section: Buyer Reference) ═══
    buyer_reference_pm = models.CharField(max_length=300, blank=True, help_text='Procurement Manager (e.g., Ms.Richa Thomas)')
    buyer_reference_email = models.EmailField(blank=True, help_text='Email fetched from the selected RADAI employee')
    buyer_reference_pe = models.CharField(max_length=300, blank=True, help_text='Procurement Engineer (e.g., Ms.Sukanya Ravichandran)')
    
    # Details
    title = models.CharField(max_length=300)
    description = models.TextField(blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='draft')
    category = models.CharField(max_length=50)
    form_note = models.CharField(max_length=200, default='(PO no. to be used in all documents)', help_text='Form usage note')
    
    # Financial (soft-coded for AI extraction)
    net_amount = models.DecimalField(max_digits=15, decimal_places=2, null=True, blank=True,
                                    help_text='Net after discounts, recorded when the user confirms VAT treatment.')
    vat_basis = models.CharField(max_length=16, choices=VAT_BASIS_CHOICES, default='unconfirmed')
    total_amount = models.DecimalField(max_digits=15, decimal_places=2)
    currency = models.CharField(max_length=10, default='USD')
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    vat_percentage = models.DecimalField(max_digits=5, decimal_places=2, default=5.00, help_text='VAT/Tax percentage (e.g., 5% for UAE)')
    discount_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    
    # Payment Terms (soft-coded for extraction from PO documents)
    payment_terms = models.CharField(max_length=300, blank=True, help_text='e.g., 45 days net for agreed payment milestones')
    payment_mode = models.CharField(max_length=100, blank=True, default='Bank Transfer', help_text='Payment method (Bank Transfer, LC, etc.)')
    delivery_terms = models.CharField(max_length=200, blank=True, help_text='e.g., Services completed and accepted, FOB, CIF')
    marking = models.CharField(max_length=100, blank=True, help_text='Shipment marking (e.g., RAD-PRJ-PUR-0014)')
    payment_milestones = models.JSONField(default=list, blank=True, help_text='Payment schedule milestones')
    # Example: [{'milestone': 'Draft Report', 'percentage': 60, 'amount': 2400, 'due_date': '2026-02-15'}]
    workshop_rates = models.JSONField(default=dict, blank=True, help_text='Workshop day rates for services')
    # Example: {'chairman': 1200, 'scribe': 400, 'currency': 'USD'}
    
    # ═══ PROJECT LINKAGE (Master Database Integration) ═══
    # Professional project-based procurement with master database
    project = models.ForeignKey(
        'Project',  # FK to master Project table
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='purchase_orders',
        help_text='Link to master project registry'
    )
    project_number = models.CharField(
        max_length=100, blank=True, db_index=True,
        help_text='Project code (for AI extraction / legacy compatibility)'
    )
    project_manager = models.CharField(max_length=200, blank=True, help_text='Project Manager name (soft-coded)')
    budget_allocation = models.ForeignKey(
        'Budget',  # FK to project budget line
        null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='purchase_orders',
        help_text='Link to specific budget line item'
    )
    budget = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True,
        help_text='Allocated budget for this PO (deprecated, use budget_allocation FK)'
    )
    
    # ═══ DETAILED PROJECT INFORMATION (Template Page 2) ═══
    end_client = models.CharField(max_length=300, blank=True, help_text='End client name (e.g., ADNOC Gas)')
    contractor = models.CharField(max_length=300, blank=True, help_text='Main contractor (e.g., REJLERS INTERNATIONAL ENGINEERING SOLUTIONS AB)')
    subcontractor = models.CharField(max_length=300, blank=True, help_text='Subcontractor name (e.g., VELIMOR MIDDLE EAST CONSULTANCY LLC)')
    company_agreement_no = models.CharField(max_length=100, blank=True, help_text='Company agreement number (e.g., 4700024202)')
    rad_project_no = models.CharField(max_length=100, blank=True, help_text='RAD Project number (e.g., 5900927)')
    
    # Items
    items = models.JSONField(default=list, blank=True)
    receiving_basis = models.JSONField(
        default=dict, blank=True,
        help_text='Audited receiving-only source review; written by the receiving-basis command.',
    )
    items_table_headers = models.JSONField(
        default=dict,
        blank=True,
        help_text='Editable column headings used by the PO items and pricing tables',
    )
    # Example: [{'item': 'Laptop', 'qty': 2, 'unit_price': 1500, 'total': 3000}]
    
    # Dates (soft-coded for AI extraction)
    po_date = models.DateField(auto_now_add=True)
    start_date = models.DateField(null=True, blank=True, help_text='Service/Project start date')
    end_date = models.DateField(null=True, blank=True, help_text='Service/Project end date')
    expected_delivery = models.DateField(null=True, blank=True)
    actual_delivery = models.DateField(null=True, blank=True)
    
    # Oil & Gas Industry Specific
    material_specifications = models.JSONField(default=dict, blank=True)  # Material grades, standards
    required_certifications = models.JSONField(default=list, blank=True)  # MTC, MTR, COC, etc.
    inspection_requirements = models.TextField(blank=True)  # Third-party inspection requirements
    witness_inspection = models.BooleanField(default=False)  # Client witness inspection required
    heat_numbers_required = models.BooleanField(default=False)  # Material traceability
    ndt_requirements = models.TextField(blank=True)  # Non-destructive testing requirements
    
    # Compliance & Standards
    applicable_standards = models.JSONField(default=list, blank=True)  # API, ASME, ASTM standards
    material_grade = models.CharField(max_length=100, blank=True)  # e.g., API 5L X65, ASTM A106 Gr. B
    pressure_rating = models.CharField(max_length=50, blank=True)  # Pressure class/rating
    temperature_rating = models.CharField(max_length=50, blank=True)  # Temperature range
    
    # ═══ INVOICE TRACKING (A/P Integration) ═══
    # Professional linkage to vendor invoices for payment tracking
    # Enables PO → Invoice reconciliation and 3-way matching
    related_invoices = models.ManyToManyField(
        'finance.Invoice',  # Link to apps.finance.Invoice (A/P invoices)
        blank=True,
        related_name='purchase_orders',
        help_text='Vendor invoices against this PO'
    )
    invoice_status = models.CharField(
        max_length=20,
        choices=[
            ('not_invoiced', 'Not Invoiced'),
            ('partially_invoiced', 'Partially Invoiced'),
            ('fully_invoiced', 'Fully Invoiced'),
            ('over_invoiced', 'Over Invoiced'),  # Invoice amount > PO amount
        ],
        default='not_invoiced',
        help_text='Invoice reconciliation status'
    )
    total_invoiced_amount = models.DecimalField(
        max_digits=15, decimal_places=2, default=0,
        help_text='Sum of all related invoice amounts'
    )
    
    # ═══ APPROVAL SECTION (Template: Approved by) ═══
    approved_by_name = models.CharField(max_length=300, blank=True, help_text='Approver name (soft-coded string, e.g., Jarmo Suominen)')
    approved_by_title = models.CharField(max_length=300, blank=True, help_text='Approver title (e.g., Senior VP, Middle East, CEO)')
    approved_date = models.DateField(null=True, blank=True, help_text='Date when PO was approved')
    approved_at = models.DateTimeField(null=True, blank=True, help_text='Exact timestamp when final PO approval was recorded')
    approval_signature = models.TextField(blank=True, help_text='Digital signature image snapshot (data URL or S3 URL)')
    approval_stamp = models.TextField(blank=True, help_text='Company stamp image (S3 URL)')

    # ═══ MULTI-STAGE APPROVAL WORKFLOW (Form Section: Approval Status Log) ═══
    technical_approver = models.CharField(max_length=200, blank=True, help_text='Assigned technical approver name or identifier')
    financial_approver = models.CharField(max_length=200, blank=True, help_text='Assigned financial approver name or identifier')
    management_approver = models.CharField(max_length=200, blank=True, help_text='Assigned management approver name or identifier')
    approval_log = models.JSONField(
        default=list,
        blank=True,
        help_text='Approval stage log list: [{"stage": "Technical Approval", "approver": "", "status": "Pending", "date": "", "comments": ""}]'
    )
    final_approver_notes = models.TextField(blank=True, help_text='Final sign-off notes and approval handover comments')
    
    # ═══ ORDER CONFIRMATION (Template: Vendor Response Section) ═══
    confirmation_date = models.DateField(null=True, blank=True, help_text='Date vendor confirmed the order')
    seller_contact_person = models.CharField(max_length=300, blank=True, help_text='Seller contact person name')
    seller_phone = models.CharField(max_length=50, blank=True, help_text='Seller phone number')
    seller_fax = models.CharField(max_length=50, blank=True, help_text='Seller fax number')
    seller_email = models.CharField(max_length=200, blank=True, help_text='Seller email address')
    seller_address = models.TextField(blank=True, help_text='Seller office or registered address')
    
    # ═══ CONTRACT SECTIONS (Template: Detailed requirements) ═══
    scope_of_services = models.TextField(blank=True, help_text='Detailed scope of work/services')
    safety_requirements = models.TextField(blank=True, help_text='HSEQ regulations and safety requirements')
    variations_clause = models.TextField(blank=True, help_text='Contract variation and change management terms')
    time_schedule = models.TextField(blank=True, help_text='Time schedule and milestones')
    reporting_meetings = models.TextField(blank=True, help_text='Reporting and meeting requirements')
    performance_requirements = models.TextField(blank=True, help_text='Performance of services requirements')
    contact_persons = models.JSONField(default=dict, blank=True, help_text='Contact persons by role')
    # Example: {
    #   'technical': [{'name': 'Saad Majid', 'email': 'saad.majid@rejlers.ae'}],
    #   'project_team': [{'name': 'Pravin Kumar', 'email': 'pravin.kumar@rejlers.ae'}],
    #   'commercial': [{'name': 'Richa Hannah Thomas', 'email': 'richa@rejlers.ae'}]
    # }
    
    # People
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='pos_created')
    approved_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='pos_approved')
    
    # Metadata
    terms_and_conditions = models.TextField(blank=True)
    notes = models.TextField(blank=True)
    attachments = models.JSONField(default=list, blank=True)
    
    class Meta:
        db_table = 'procurement_orders'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['po_number']),
            models.Index(fields=['vendor', 'status']),
            models.Index(fields=['status']),
            models.Index(fields=['-created_at']),
        ]
    
    def __str__(self):
        return f"{self.po_number}: {self.title}"

    # ═══ BUSINESS LOGIC METHODS (Soft-Coded) ═══
    
    def update_invoice_status(self):
        """
        Recalculate invoice status based on related invoices.
        Soft-coded 3-way matching logic: PO ↔ Invoice ↔ Receipt
        """
        from django.db.models import Sum
        total_invoiced = self.related_invoices.aggregate(
            total=Sum('total_amount')
        )['total'] or 0
        
        self.total_invoiced_amount = total_invoiced
        
        if total_invoiced == 0:
            self.invoice_status = 'not_invoiced'
        elif total_invoiced < self.total_amount:
            self.invoice_status = 'partially_invoiced'
        elif total_invoiced == self.total_amount:
            self.invoice_status = 'fully_invoiced'
        else:
            self.invoice_status = 'over_invoiced'
        
        self.save(update_fields=['invoice_status', 'total_invoiced_amount'])
    
    def get_budget_variance(self):
        """Calculate variance against allocated budget"""
        if not self.budget_allocation:
            return None
        allocated = self.budget_allocation.allocated_amount
        return self.total_amount - allocated
    
    def is_over_budget(self):
        """Check if PO exceeds allocated budget"""
        variance = self.get_budget_variance()
        return variance > 0 if variance is not None else False
    
    def get_project_display(self):
        """Get project name/number for display (smart fallback)"""
        if self.project:
            return f"{self.project.project_number} - {self.project.project_name}"
        elif self.project_number:
            return self.project_number
        return "No Project Assigned"
    
    def auto_link_project(self):
        """
        Auto-link to Project master table by matching project_number.
        Enables migration from string-based to FK-based project tracking.
        """
        if self.project or not self.project_number:
            return False
        
        try:
            project = Project.objects.get(project_number=self.project_number)
            self.project = project
            self.save(update_fields=['project'])
            return True
        except Project.DoesNotExist:
            return False
        except Project.MultipleObjectsReturned:
            # Log warning - data integrity issue
            return False


class Receipt(TimeStampedModel):
    """
    Goods Receipt - Track deliveries and receiving
    """
    
    STATUS_CHOICES = [
        ('pending', 'Pending Inspection'),
        ('accepted', 'Accepted'),
        ('rejected', 'Rejected'),
        ('partial', 'Partially Accepted'),
    ]
    CONDITION_CHOICES = [
        ('good', 'Accepted with no damage'),
        ('damaged', 'Damage observed'),
        ('not_inspected', 'Not inspected'),
    ]
    DELIVERY_STATUS_CHOICES = [
        ('full', 'Full'),
        ('partial', 'Partial'),
        ('rejected', 'Rejected'),
    ]
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    receipt_number = models.CharField(max_length=50, unique=True, db_index=True)
    purchase_order = models.ForeignKey(PurchaseOrder, on_delete=models.CASCADE, related_name='receipts')
    
    # Receipt details
    receipt_date = models.DateField(default=timezone.localdate)
    received_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='receipts_received')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    
    # Items received
    items_received = models.JSONField(default=list, blank=True)
    # Example: [{'item': 'Laptop', 'ordered_qty': 2, 'received_qty': 2, 'accepted_qty': 2}]
    
    # Quality check
    quality_check_passed = models.BooleanField(null=True, blank=True, default=None)
    inspection_notes = models.TextField(blank=True)
    
    # Oil & Gas Quality & Compliance
    certificates_received = models.JSONField(default=list, blank=True)  # MTC, MTR, COC received
    heat_numbers = models.JSONField(default=list, blank=True)  # Material heat numbers for traceability
    inspector_name = models.CharField(max_length=200, blank=True)  # Third-party inspector
    inspection_agency = models.CharField(max_length=200, blank=True)  # SGS, Bureau Veritas, etc.
    inspection_report_number = models.CharField(max_length=100, blank=True)
    ndt_performed = models.BooleanField(default=False)  # Non-destructive testing performed
    ndt_results = models.TextField(blank=True)  # NDT test results
    dimensional_check_passed = models.BooleanField(null=True, blank=True, default=None)
    visual_inspection_passed = models.BooleanField(null=True, blank=True, default=None)
    material_verification_passed = models.BooleanField(null=True, blank=True, default=None)  # PMI test passed
    
    # Metadata
    delivery_note_number = models.CharField(max_length=100, blank=True)
    delivery_location = models.CharField(max_length=300, blank=True)
    supplier_reference = models.CharField(max_length=100, blank=True)
    condition = models.CharField(max_length=20, choices=CONDITION_CHOICES, blank=True)
    # Delivery declarations do not change pending/accepted inspection disposition.
    delivery_status = models.CharField(max_length=20, choices=DELIVERY_STATUS_CHOICES, blank=True)
    exception_reason = models.TextField(max_length=4000, blank=True)
    notes = models.TextField(blank=True)
    attachments = models.JSONField(default=list, blank=True)
    operation_key = models.UUIDField(null=True, blank=True, unique=True, editable=False)
    command_fingerprint = models.CharField(max_length=64, blank=True, editable=False)
    workflow_history = models.JSONField(default=list, blank=True, editable=False)
    
    class Meta:
        db_table = 'procurement_receipts'
        ordering = ['-receipt_date']
        indexes = [
            models.Index(fields=['receipt_number']),
            models.Index(fields=['purchase_order', 'status']),
            models.Index(fields=['-receipt_date']),
        ]
    
    def __str__(self):
        return f"GRN-{self.receipt_number} for {self.purchase_order.po_number}"


class ProcurementReportingSnapshot(models.Model):
    """Immutable, reproducible procurement command-centre result."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    schema_version = models.CharField(max_length=20, default='1.0')
    definition_version = models.CharField(max_length=20, default='2026.1')
    scope = models.JSONField(default=dict)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    reporting_currency = models.CharField(max_length=8, blank=True)
    payload = models.JSONField(default=dict)
    checksum = models.CharField(max_length=64, unique=True, editable=False)
    created_by = models.ForeignKey(
        User, null=True, on_delete=models.SET_NULL,
        related_name='procurement_reporting_snapshots',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'procurement_reporting_snapshots'
        ordering = ['-created_at']
        indexes = [models.Index(fields=['period_end', '-created_at'])]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError('Procurement reporting snapshots are immutable.')
        canonical = json.dumps(self.payload, sort_keys=True, separators=(',', ':'), default=str)
        self.checksum = hashlib.sha256(canonical.encode('utf-8')).hexdigest()
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Procurement reporting snapshots are immutable.')


class ProcurementCalculationAudit(models.Model):
    """Metric inputs and results captured with an immutable snapshot."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    snapshot = models.ForeignKey(
        ProcurementReportingSnapshot, on_delete=models.PROTECT, related_name='calculations'
    )
    metric_key = models.CharField(max_length=100)
    definition_version = models.CharField(max_length=20, default='2026.1')
    inputs = models.JSONField(default=dict)
    result = models.JSONField(default=dict)
    calculated_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'procurement_calculation_audits'
        ordering = ['metric_key']
        constraints = [
            models.UniqueConstraint(
                fields=['snapshot', 'metric_key'], name='proc_calc_snapshot_metric_uniq'
            )
        ]

    def save(self, *args, **kwargs):
        if self.pk and type(self).objects.filter(pk=self.pk).exists():
            raise ValueError('Procurement calculation audits are immutable.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('Procurement calculation audits are immutable.')


class PODocument(TimeStampedModel):
    """
    Uploaded PO/PR PDF document - stores S3 reference and AI-extracted data.
    One record per uploaded file; linked to a PurchaseOrder once confirmed.
    """

    EXTRACTION_STATUS_CHOICES = [
        ('pending', 'Pending Extraction'),
        ('processing', 'Processing'),
        ('completed', 'Extraction Completed'),
        ('failed', 'Extraction Failed'),
    ]

    DOC_TYPE_CHOICES = [
        ('purchase_order', 'Purchase Order'),
        ('purchase_requisition', 'Purchase Requisition'),
        ('unknown', 'Unknown'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Source file
    original_filename = models.CharField(max_length=300)
    s3_key = models.CharField(max_length=500, blank=True)
    s3_url = models.TextField(blank=True)
    file_size_bytes = models.PositiveIntegerField(default=0)

    # Detection
    document_type = models.CharField(max_length=30, choices=DOC_TYPE_CHOICES, default='unknown')
    extraction_status = models.CharField(max_length=20, choices=EXTRACTION_STATUS_CHOICES, default='pending')
    extraction_error = models.TextField(blank=True)

    # AI extracted payload — mirrors all PO/PR fields
    extracted_data = models.JSONField(default=dict, blank=True)

    # Audit
    uploaded_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='po_documents_uploaded')
    confirmed_po = models.ForeignKey(
        PurchaseOrder, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='source_documents',
        help_text='Populated once user confirms the extracted data as a real PO'
    )

    class Meta:
        db_table = 'procurement_po_documents'
        ordering = ['-created_at']

    def __str__(self):
        return f"PODoc:{self.original_filename} [{self.extraction_status}]"


class ProjectRelationshipResolution(models.Model):
    """Immutable audit record for canonical Procurement project assignments."""

    RECORD_TYPE_CHOICES = [
        ('procurement_project', 'Procurement Project'),
        ('purchase_requisition', 'Purchase Requisition'),
        ('purchase_order', 'Purchase Order'),
        ('invoice', 'Invoice'),
    ]
    RESOLUTION_CHOICES = [
        ('manual', 'Manual'),
        ('propagated', 'Propagated'),
        ('exception', 'Exception'),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    record_type = models.CharField(max_length=30, choices=RECORD_TYPE_CHOICES, db_index=True)
    record_id = models.CharField(max_length=64, db_index=True)
    previous_enterprise_project = models.ForeignKey(
        'core.Project', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
    )
    enterprise_project = models.ForeignKey(
        'core.Project', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='procurement_relationship_resolutions',
    )
    resolution = models.CharField(max_length=20, choices=RESOLUTION_CHOICES, default='manual')
    reason = models.CharField(max_length=500, blank=True)
    resolved_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name='procurement_project_resolutions',
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'procurement_project_relationship_resolutions'
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['record_type', 'record_id'], name='proc_rel_record_idx'),
            models.Index(fields=['-created_at'], name='proc_rel_created_idx'),
        ]
