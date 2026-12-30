"""Module/action policy shared by route guards and explicit DRF permissions.

More specific route prefixes precede their parent. Public and independently
authenticated workflows are exempted by callback identity, never by user input.
"""
import re

from django.db import models
from django.utils import timezone


ROUTE_MODULES = {
    'dashboard/executive/': 'executive_dashboard',
    'pid/pressure-instruments/': 'process_datasheet',
    'pid/instrument-index/': 'instrument_index',
    'pid/cable-block-diagram/': 'instrument_datasheet',
    'pid/equipment-registers/': 'pid_equipment_list',
    'pid/equipment/': 'pid_equipment_list',
    'pid/': 'pid_analysis', 'pid-export/': 'pid_analysis',
    'pid-verification/extract-valve-mto/': 'piping_pms',
    'valve-mto/': 'piping_pms',
    'pid-verification/': 'pid_analysis', 'pid-checker-v2/': 'pid_analysis',
    'pfd/': 'pfd_to_pid', 'pfd-quality/': 'pfd_quality',
    'crs/': 'crs_documents', 'designiq/lists/': 'pid_line_list',
    'designiq/critical-lists/': 'piping_critical_line_list',
    'designiq/': 'designiq', 'data-mining/': 'data_mining',
    'process-datasheet/': 'process_datasheet',
    'electrical-datasheet/': 'electrical_datasheet',
    'electrical-checklist/': 'electrical_checklist',
    'sld-verification/': 'electrical_sld',
    'instrument-tools/cable-block-diagram/': 'instrument_datasheet',
    'instrument-tools/cable-schedule/': 'instrument_datasheet',
    'instrument-tools/': 'instrument_io_list',
    'instrument-io-workflow/': 'instrument_io_list',
    'cross-recommendation/': 'designiq', 'non-teff/': 'non_teff_metadata',
    'spec-customization/': 'spec_customization',
    'valve-standards/': 'valve_standards_reference',
    'core/s3/': 'file_storage', 'wrench/': 'wrench_integration',
    'project-control/': 'project_control', 'projects/': 'project_control',
    'planning-intelligence/': 'planning_package',
    'procurement/vendors/': 'procurement_vendors',
    'procurement/requisitions/': 'procurement_requisitions',
    'procurement/orders/': 'procurement_orders',
    'procurement/po-documents/': 'procurement_orders',
    'procurement/receipts/': 'procurement_receipts',
    'procurement/': 'procurement',
    'qhse/areas/detailed/': 'qhse_detailed', 'qhse/areas/quality/': 'qhse_quality',
    'qhse/areas/health-safety/': 'qhse_health_safety',
    'qhse/areas/environmental/': 'qhse_environmental', 'qhse/areas/energy/': 'qhse_energy',
    'qhse/audits/': 'qhse_quality', 'qhse/': 'qhse',
    'finance/invoices/combined_summary/': 'finance_overview',
    'finance/invoices/': 'finance_incoming',
    'finance/approval-routes/': 'finance_incoming',
    'finance/dashboard/': 'finance_overview',
    'finance/employee-salary-info/': 'payroll', 'finance/salary-components/': 'payroll',
    'finance/employee-salary-components/': 'payroll', 'finance/payroll-runs/': 'payroll',
    'finance/salary-approvals/': 'payroll', 'finance/salary-emails/': 'payroll',
    'finance/salary-audit-logs/': 'payroll', 'finance/payroll-schedule/': 'payroll',
    'finance/payroll-workflows/': 'payroll',
    'finance/': 'finance_salary', 'invoice-tracker/': 'finance_outgoing',
    'sales/clients/': 'sales_clients', 'sales/contacts/': 'sales_clients',
    'sales/analytics/clients/': 'sales_clients',
    'sales/deals/': 'sales_opportunities', 'sales/activities/': 'sales_opportunities',
    'sales/analytics/pipeline/': 'sales_opportunities',
    'sales/analytics/activities/': 'sales_opportunities',
    'sales/quotes/': 'sales_proposals', 'sales/frameworks/': 'sales_frameworks',
    'sales/forecasts/': 'sales_forecasts', 'sales/project-handovers/': 'sales_handovers',
    'sales/mailbox-connections/': 'sales_email_intake', 'sales/email-intakes/': 'sales_email_intake',
    'sales/company-evidence/': 'sales_company_evidence',
    'sales/commercial-criteria/': 'sales_commercial_criteria',
    'sales/': 'sales_overview',
    'hr/self-service-workspace/': 'hr_self_service',
    'hr/service-requests/': 'hr_self_service',
    'hr/': 'hr_management', 'payroll/': 'payroll', 'payroll-engine/': 'payroll',
    'onboarding/': 'hr_onboarding', 'site-visits/': 'timesheet',
    'timesheet/my-attendance/': 'hr_self_service', 'timesheet/': 'timesheet',
    'enquiry/': 'enquiry_management', 'enquiries/': 'enquiry_management',
    'rbac/users/': 'user_mgmt', 'user-management/': 'user_mgmt', 'users/employees/': 'hr_management',
    'rbac/profile-documents/': 'user_mgmt',
    'rbac/roles/': 'role_access_mgmt', 'rbac/modules/': 'role_access_mgmt',
    'rbac/permissions/': 'role_access_mgmt', 'rbac/access-requests/': 'role_access_mgmt',
    'rbac/organizations/': 'org_settings', 'rbac/audit-logs/': 'audit_logs',
    'rbac/storage/': 'file_storage', 'rbac/analytics/': 'admin_dashboard',
    'rbac/admin/': 'admin_dashboard', 'rbac/ai-champion/': 'ai_champion',
    # System-wide usage analytics (all users' roster and activity): administrators and
    # roles explicitly granted the Admin Dashboard service only (V-03).
    'usage/': 'admin_dashboard',
    'dashboard/personal/project-control/': 'project_control',
    'dashboard/aws-status/': 'file_storage', 'dashboard/aws-report/': 'file_storage',
    'analytics/': 'reports', 'marketing-analytics/': 'reports',
    # Business routes missing from the original map — added to close authorization gaps.
    # Longest-prefix match is used, so parent prefixes cover sub-routes.
    'engineering/piping/critical-line-list/': 'piping_critical_line_list',
    'electrical-comparison/': 'electrical_datasheet',
    'file-replica/': 'file_storage',
    # project-organizer/ is intentionally unmapped: it is the shared cross-tool
    # project registry (used by Valve MTO, spec customization, etc.) whose views
    # already enforce authentication plus owner/admin modification rules. Mapping
    # it to a single business module (e.g. project_control) denies every engineer
    # without that module, blocking project creation from unrelated tools.
}

# These handlers retain their existing token/API-key or requester/owner checks.
INDEPENDENT_WORKFLOWS = {
    ('apps.instrument_tools.views', 'MetaView'),
    ('apps.finance.views', 'get_approval_details'),
    ('apps.finance.views', 'approval_action'),
    ('apps.timesheet.mirror_views', 'ingest_events'),
    ('apps.timesheet.mirror_views', 'heartbeat'),
    ('apps.timesheet.mirror_views', 'ingest_users'),
    ('apps.sales.intake_views', 'sales_email_intake'),
    # File server connector: no RADAI user; each call authenticates with its source's own token (agent_source).
    *{('apps.file_replica.views', name) for name in (
        'agent_config', 'agent_start', 'agent_inventory', 'agent_heartbeat', 'agent_complete', 'agent_content')},
    # Disabled outside the opt-in local test pilot; validates the intake key,
    # exact source bytes and the current reviewed actor's record/action scope.
    ('apps.sales.email_archive_files', 'sales_test_archive_files'),
    *{('apps.core.views_enquiry', name) for name in (
        'submit_enquiry', 'enquiry_options', 'public_enquiry_feedback',
        'my_enquiries', 'my_enquiry_detail', 'my_enquiry_response',
        'my_enquiry_resolution', 'my_enquiry_feedback', 'enquiry_attachment_download',
        'requisition_approval')},
}

# Account bootstrap and owner-scoped profile operations do not require module grants.
SELF_SERVICE_ACTIONS = {
    'ProfileDocumentViewSet': {
        'list', 'retrieve', 'create', 'update', 'partial_update', 'destroy',
        'document_types', 'document_types_profile', 'document_types_onboarding',
        'document_types_by_category', 'expiring_soon',
    },
    'EmployeeProfileViewSet': {'my_employee_profile', 'upload_my_profile_photo', 'my_signature', 'my_digital_stamp'},
    'UserProfileViewSet': {
        'me', 'my_profile', 'profile_completeness', 'my_permissions', 'my_modules', 'change_password',
        'reporting_managers', 'organization_catalog',
    },
    'AIChampionViewSet': {'track_activity'},
    'PermissionViewSet': {'check_permission', 'my_permissions'},
    'ModuleViewSet': {'my_modules'},
    'AccessRequestViewSet': {'mine', 'create'},
    # Leave self-service (Employee Profile / ESS page). Every queryset below
    # already self-scopes to the requester — non-HR users only ever see or
    # touch their OWN records (LeaveRequestViewSet.get_queryset,
    # EmployeeLeaveRecordViewSet mine-scoping) — so authentication alone is
    # sufficient for these operations. Approval actions (approve / reject /
    # rm_approve / rm_reject) and HR carryforward edits (partial_update) stay
    # module-gated, as do the all-employee aggregates leave_calendar /
    # annual_leave_balance.
    'LeaveTypeViewSet': {'list', 'retrieve'},
    'LeaveRequestViewSet': {'list', 'retrieve', 'create', 'cancel', 'pending_for_me', 'manager_options', 'referral_options'},
    'EmployeeLeaveRecordViewSet': {'list', 'retrieve'},
    # Payroll self-service: these two actions only ever return the requester's
    # own payslips from released runs (PayslipViewSet._my_released_payslips).
    # Every other payslip operation stays module-gated.
    'PayslipViewSet': {'mine', 'mine_download'},
    # Only the signed-in person's own pending decisions (assigned_approvals.py).
    'AssignedApprovalsView': {'list'},
}

# These operations perform their own requester/stage-assignee checks. They do
# not confer access to the module register; explicit user action denies still win.
RECORD_SCOPED_ACTIONS = {
    ('apps.procurement.views', 'PurchaseOrderViewSet'): {
        'retrieve', 'pending_for_me', 'approve', 'reject',
        'uploaded_documents', 'uploaded_document_content',
    },
    ('apps.procurement.views', 'PurchaseRequisitionViewSet'): {
        'retrieve', 'uploaded_document_content', 'approval_record_pdf', 'pending_for_me', 'pm_approve', 'pm_reject', 'vp_approve', 'vp_reject',
        'eng_manager_approve', 'eng_manager_reject', 'manager_projects_approve',
        'manager_projects_reject', 'process_dynamic_approval', 'process_dynamic_rejection',
    },
    # Approvers outside HR: the decision is open only to the person the record is
    # currently assigned to (each view's record_scoped_approval_allowed). It never
    # opens the HR or payroll registers, which keep their module grants.
    ('apps.payroll.views', 'LeaveRequestViewSet'): {'approve', 'reject', 'rm_approve', 'rm_reject', 'refer_to'},
    ('apps.payroll.views', 'DailyWorkLogViewSet'): {'approve', 'reject'},
    ('apps.hr_core.views', 'OvertimeRequestViewSet'): {'approve', 'reject'},
    ('apps.hr_core.views', 'EmployeeServiceRequestViewSet'): {'approve', 'reject'},
    ('apps.hr_core.views', 'PromotionCaseViewSet'): {'approve', 'reject'},
    ('apps.hr_core.views', 'PerformanceGoalViewSet'): {'approve'},
    ('apps.site_visits.views', 'SiteVisitRequestViewSet'): {'approve', 'reject'},
    ('apps.onboarding.views', 'OffboardingRecordViewSet'): {'project_manager_decision', 'hr_approval_decision', 'exit_review'},
}

READ_OPERATIONS = {'list', 'retrieve', 'preview', 'stats', 'statistics', 'summary',
                   'dashboard', 'status', 'health', 'search', 'lookup',
                   'check_permission', 'check_access', 'check_pr_number', 'by_module', 'options',
                   'discover_svc_url', 'test_connection', 'ai_settings_test', 'payment_batch_status'}
UPDATE_OPERATIONS = {'update', 'partial_update', 'assign', 'unassign', 'reassign',
                     'source_approvals', 'source_review', 'link_purchase_order',
                     'revoke', 'cancel', 'submit', 'restore', 'resolve', 'ignore',
                     'implement', 'transition', 'complete', 'close', 'reopen',
                     'activate', 'deactivate', 'mark', 'set', 'edit', 'save',
                     'review_access', 'permission_overrides', 'flush', 'sync',
                     'acknowledge', 'accounting_posted', 'apply_benefit', 'apply_deduction',
                     'ai_settings', 'bulk_deduction_action', 'bulk_deduction_reverse',
                     'change_password', 'change_status', 'checkout', 'connect_my_outlook',
                     'connect_outlook', 'disconnect_outlook', 'configure_sync', 'dismiss', 'enter_negotiation',
                     'force_revert', 'fulfill', 'inject_token', 'investigate', 'link_radai_account',
                     'lock', 'move_stage', 'progress', 'rate_vendor', 'reassign_approver_action',
                     'reassign_reviewer_action', 'rebuild_generated_logic', 'piping_guidance', 'recalculate',
                     'request_type',
                     'recheck', 'recheck_output', 'reconcile', 'reconcile_status', 'recompute',
                     'refresh', 'regenerate', 'repair_identity', 'reprocess', 'request_revision',
                     'resend_missing_approvals', 'reset_password', 'retry', 'return_for_correction',
                     'reverse', 'revert', 'review', 'reviews', 'stop', 'supersede', 'validate',
                     'validate_item', 'remove_member', 'calculate', 'escalate_rejection', 'refer_rejection'}
APPROVE_OPERATIONS = {'accept', 'approval_decision', 'bid_decision', 'confirm_po', 'decide',
                      'decision', 'deny', 'issue', 'payment_batch', 'payment_operations',
                      'process_dynamic_approval', 'process_dynamic_rejection',
                      'project_manager_decision', 'publish', 'review_decision'}
CREATE_OPERATIONS = {
    'add_comment', 'add_company_response', 'add_contractor_response', 'add_dependency',
    'add_documents', 'add_fact', 'add_hold', 'add_member', 'add_revision', 'add_step',
    'ai_takeoff', 'analyze', 'analyze_chain', 'analyze_five_stages', 'analyze_hybrid', 'ask',
    'attach_file', 'base_extraction', 'baseline', 'batch_quality_check', 'batch_upload',
    'build_generation_plan_action', 'build_schedule_basis_action', 'build_workable_plan',
    'bulk_create', 'bulk_import', 'bulk_send_approved', 'bulk_send_email', 'bulk_upload',
    'calculate_health_score', 'calculate_win_probability', 'capture_controls', 'capture_message', 'cell_comments',
    'change_detection', 'clone', 'combined_upload', 'comment', 'comments', 'compliance_check',
    'convert_to_opportunity', 'convert_to_po', 'convert_to_project', 'create_employee',
    'create_project', 'create_revision', 'create_share', 'create_version', 'duplicate',
    'ensure_employee_workflow', 'execute_pipeline', 'extract', 'extract_checklist', 'extract_data',
    'extract_from_pdf', 'extract_handwriting', 'extract_pdf_comments', 'generate',
    'generate_dg_datasheet', 'generate_forecast', 'generate_lv_switchgear_datasheet', 'generate_qr',
    'generate_smart_datasheet', 'generate_switchgear_datasheet', 'generate_transformer_datasheet',
    'generate_upload_url', 'governance_comments', 'governance_items', 'import_boq', 'import_excel',
    'import_full_xlsx', 'import_reviewed', 'import_signed_pdf', 'import_xlsx', 'intelligent_generate', 'kpi_ask',
    'library_watch_start', 'link_opportunity', 'materialize', 'my_signature', 'my_digital_stamp', 'outcomes', 'output_drawings', 'process', 'radai_training',
    'force_fresh_extract', 'quality_check', 're_extract', 'recommend_vendors', 'reserve_number',
    'resolve_compare_choice', 'run_assurance',
    'run_three_way_match', 'save_output', 'score_lead', 'send_email', 'send_test_mail',
    'send_test_teams', 'send_to_client', 'send_to_vendor', 'smart_upload', 'snapshots', 'start',
    'start_checklist_stage', 'start_it_checklist', 'start_review', 'start_verification',
    'suggest_cell', 'test_with_s3_pfd', 'track_activity', 'track_ai_usage', 'trigger', 'trigger_now',
    'upload', 'upload_adjustments', 'upload_and_add_revision', 'upload_and_process',
    'upload_attachment', 'upload_enriched_pid', 'upload_external', 'upload_file',
    'upload_my_profile_photo', 'upload_pfd', 'upload_pid', 'upload_profile_photo',
    'upload_reference_doc', 'use', 'use_template', 'validate_diagram', 'verify', 'verify_pid',
    'verify_transformer_datasheet', 'verify_upload',
}


# A DRF format-suffix route ("sales/quotes.json") is the same resource as "sales/quotes/".
# Registered patterns carry the suffix as a regex group, request paths as ".<format>".
_PATTERN_FORMAT_SUFFIX = re.compile(r'\\\.\(\?P<format>[^)]*\)[/?$]*$')


def route_module(path, format_suffix=None):
    path = re.sub(r'^/?api/v\d+/', '', path)
    path = _PATTERN_FORMAT_SUFFIX.sub('/', path)
    if format_suffix:
        path = re.sub(r'\.%s/?$' % re.escape(format_suffix), '/', path)
    return next((ROUTE_MODULES[prefix] for prefix in sorted(ROUTE_MODULES, key=len, reverse=True)
                 if path.startswith(prefix)), None)


def is_onboarding_request(request, view):
    """Recognize onboarding routes without widening shared offboarding access."""
    if view is None or view.__class__.__module__ != 'apps.onboarding.views':
        return False
    if view.__class__.__name__ == 'OnboardingRecordViewSet':
        return True
    if view.__class__.__name__ != 'ChecklistViewSet':
        return False
    operation = getattr(view, 'action', '')
    if operation == 'list':
        return bool((request.query_params.get('onboarding_record') or request.query_params.get('workflow') == 'onboarding')
                    and not request.query_params.get('offboarding_record'))
    if operation == 'create':
        return bool(request.data.get('onboarding_record') and not request.data.get('offboarding_record'))
    identifier = getattr(view, 'kwargs', {}).get('pk')
    if not identifier:
        return False
    # The saved parent, never a PATCH payload, selects the workflow policy.
    from apps.onboarding.models import Checklist
    try:
        return Checklist.objects.filter(
            pk=identifier, onboarding_record__isnull=False, offboarding_record__isnull=True,
        ).exists()
    except (TypeError, ValueError):
        return False


def operation_action(request, view):
    """Custom operation semantics take precedence over the HTTP method."""
    method = getattr(request, 'method', 'GET')
    if method == 'OPTIONS':
        return None
    explicit = getattr(view, 'permission_action', None)
    if explicit:
        return explicit
    if view.__class__.__module__ == 'apps.pid_checker_v2.views':
        name = view.__class__.__name__
        if method in {'GET', 'HEAD'}:
            return 'export' if name == 'LegendWorkbookExportView' else 'read'
        if method == 'DELETE':
            return 'delete'
        if method in {'PUT', 'PATCH'}:
            return 'update'
        if name in {'TokenReportView'}:
            return 'export'
        if name in {'ValidateLineTagsView', 'CrossCheckView',
                    'EquipmentCrossCheckView', 'InstrumentCrossCheckView',
                    'CrossReferenceResultsView', 'LegendWorkbookPreviewView',
                    'DefaultSymbolImagesView', 'TestApiKeyView', 'RadAIChatView'}:
            return 'read'
        if name in {'LegendSheetActivateView', 'LineListActivateView',
                    'EquipmentListActivateView', 'InstrumentIndexActivateView',
                    'LegendLookupAddView', 'LegendLookupEditView',
                    'LegendLookupDeleteView'}:
            return 'update'
        return 'create'
    operation = getattr(view, 'action', '') or view.__class__.__name__
    if (view.__class__.__module__, view.__class__.__name__) == ('apps.sales.views', 'QuoteViewSet'):
        review_actions = {'review': 'read', 'review_bind': 'update', 'review_content': 'read',
                          'review_download': 'read', 'review_comment': 'create',
                          'review_resolve': 'update', 'review_submit': 'update',
                          'preparation': 'read', 'preparation_sources': 'read',
                          'preparation_preview': 'read', 'prepare': 'update',
                          'preparation_opportunities': 'read', 'draft_field': 'read'}
        if operation in review_actions:
            # PDF bytes additionally require the source opportunity export grant.
            return review_actions[operation]
        # Technical proposal workspace commands. Each service call also requires proposal
        # read+update (`_quote(write=True)`) and opportunity workspace access.
        workspace_actions = {'technical_proposal_workspace_generate': 'update',
                             'technical_proposal_workspace_regenerate_section': 'update',
                             'technical_proposal_workspace_review': 'update',
                             'technical_proposal_workspace_plan': 'read',
                             'technical_proposal_workspace_tender_scope': 'read',
                             'technical_proposal_workspace_job': 'read',
                             'technical_proposal_workspace_evidence_remove': 'update',
                             'technical_proposal_workspace_evidence_include': 'update',
                             'technical_proposal_workspace_section_content': 'update',
                             'technical_proposal_workspace_layout': 'update',
                             # signature and stamp placement ON/OFF re-renders the proposal
                             'technical_proposal_workspace_signing': 'update',
                             # The people picker serves only those who fill fields (Employee
                             # Master Data, work contacts); Finalize re-renders the proposal.
                             'technical_proposal_workspace_field_people': 'update',
                             'technical_proposal_workspace_finalize': 'update',
                             # Confirming the tender's type of work changes what the next generation writes.
                             'technical_proposal_workspace_work_type': 'update'}
        if operation in ('technical_proposal_workspace_evidence', 'technical_proposal_workspace_folder_update',
                         'technical_proposal_workspace_folder_source', 'technical_proposal_workspace_fields',
                         # DEC-TP-004: reading the tender analysis reads the proposal; queuing one changes it.
                         'technical_proposal_workspace_tender_analysis'):
            # Listing evidence / previewing the folder update reads the proposal; uploading or
            # storing updated template files changes it (and the opportunity documents).
            return 'read' if method in ('GET', 'HEAD') else 'update'
        if operation in workspace_actions:
            return workspace_actions[operation]
    if (view.__class__.__module__, view.__class__.__name__) == ('apps.sales.views', 'DealViewSet'):
        if operation == 'ceo_decision':
            # Any user with current Sales View access may record this decision;
            # the command rechecks current visibility and lifecycle state.
            return 'read'
        if operation in {'opportunity_analysis', 'opportunity_analysis_sources'}:
            return 'export'
        if operation in {'bid_decision_justification', 'proposal_draft_field'}:
            return 'read'
        if operation == 'bid_decision':
            from apps.sales.bid_decision_access import use_module_rbac_for_bid_decision
            if use_module_rbac_for_bid_decision():
                # Only the explicit, temporary Sales fallback uses module access.
                # The locked command rechecks record scope and explicit denies.
                return 'read'
        if operation in {'prepare_letter', 'list_letters', 'send_letter'}:
            return 'read'
        storage_actions = {'workspace': 'read', 'workspace_files': 'read', 'workspace_zip_imports': 'read',
                           'workspace_file': 'read', 'workspace_versions': 'read', 'workspace_download': 'export',
                           'workspace_setup': 'update', 'workspace_upload': 'create', 'workspace_upload_version': 'create',
                           'workspace_folder_tag': 'update', 'workspace_subfolders': 'create',
                           'workspace_file_classification': 'read' if method in ('GET', 'HEAD') else 'update',
                           'workspace_file_classification_retry': 'update',
                           'bid_preparation': 'read' if method == 'GET' else 'update',
                           'bid_preparation_candidates': 'read',
                           # Bid kick-off meeting; approving it is a business approval (business_approval_actions).
                           'kick_off': 'read' if method in ('GET', 'HEAD') else 'update',
                           'kick_off_update': 'update', 'kick_off_refresh': 'update',
                           'kick_off_presentation': 'update',
                           # The PDF view of the filed deck: the same right as downloading it.
                           'kick_off_presentation_preview': 'export'}
        if operation in storage_actions:
            return storage_actions[operation]
    if operation == 'review_assistant' and (view.__class__.__module__, view.__class__.__name__) in {
        ('apps.sales.views', 'SalesMailboxConnectionViewSet'),
        ('apps.sales.intake_views', 'SalesEmailIntakeViewSet'),
    }:
        # Source-authorized AI reading does not create mail or business records.
        return 'read'
    if view.__class__.__module__ == 'apps.procurement.views':
        # Receiving projections and historical evidence capture have explicit
        # grants; reconciliation records a pending receipt, never an approval.
        receipt_actions = {
            ('ReceiptViewSet', 'available_orders'): 'read',
            ('ReceiptViewSet', 'reconcile'): 'create',
            # Delivery confirmation belongs only to the saved recorder. The
            # command rechecks receipt/PO reads and ownership under its locks;
            # this does not confer configured technical inspection authority.
            ('ReceiptViewSet', 'confirm_delivery'): 'create',
            ('ReceiptViewSet', 'destroy'): 'delete',
            ('PurchaseOrderViewSet', 'receiving_summary'): 'read',
            ('PurchaseOrderViewSet', 'receiving_basis'): 'read',
            ('PurchaseOrderViewSet', 'correct_number'): 'update',
        }
        receiving_action = receipt_actions.get((view.__class__.__name__, operation))
        if receiving_action:
            return receiving_action
    if is_onboarding_request(request, view):
        if operation in {'employee_identity_preview', 'employee_manager_options'}:
            return 'create'
        if operation == 'owner_options':
            return 'update'
        if operation in {'start_checklist_stage', 'start_it_checklist', 'mark_completed', 'update', 'partial_update'}:
            return 'update'
    if (view.__class__.__module__ == 'apps.sales.intake_views'
            and view.__class__.__name__ == 'SalesEmailIntakeViewSet' and operation == 'reject'):
        # Inbox triage records why an email will not become a Sales request.
        return 'update'
    if method not in {'GET', 'HEAD', 'OPTIONS'} and set(getattr(view, 'business_approval_fields', ())) & set(getattr(request, 'data', {})):
        return 'approve'
    if operation in getattr(view, 'business_approval_actions', ()) and method not in {'GET', 'HEAD', 'OPTIONS'}:
        return 'approve'
    if (view.__class__.__module__ == 'apps.procurement.views'
            and view.__class__.__name__ == 'PurchaseOrderViewSet' and operation == 'preview_document'):
        # The editor may inspect a draft with create access, without allocating
        # a number or saving it. Existing document snapshots require edit access.
        return 'update' if request.data.get('order_id') else 'create'
    if (
        view.__class__.__module__ == 'apps.procurement.views'
        and view.__class__.__name__ == 'PurchaseOrderViewSet'
        and operation in {'send_to_vendor', 'reconcile_transmission'}
    ):
        return 'update'
    if (
        view.__class__.__module__ == 'apps.procurement.views'
        and view.__class__.__name__ == 'PODocumentViewSet'
        and getattr(view, 'action', '') == 'preview_signed_pdf'
        and record_workflow_not_denied(request.user, 'procurement_orders', 'read')
        and request_action_allowed(request, 'procurement_orders', 'create')
    ):
        # A creator can inspect their own new upload before saving any record.
        return 'create'
    if (
        view.__class__.__module__ == 'apps.procurement.views'
        and view.__class__.__name__ == 'PODocumentViewSet'
        and getattr(view, 'action', '') == 'reconcile'
    ):
        return 'create'
    name = getattr(view, 'action', '') or view.__class__.__name__
    name = re.sub(r'(?<!^)(?=[A-Z])', '_', name).lower().replace('-', '_')
    words = set(name.split('_'))
    route = getattr(getattr(request, 'resolver_match', None), 'url_name', '') or ''
    words.update(route.lower().replace('-', '_').split('_'))
    if name in {'retention_cleanup'}:
        return 'delete'
    if name == 'remove_member':
        return 'update'
    if words & {'delete', 'destroy', 'remove', 'purge'}:
        return 'delete'
    if name in APPROVE_OPERATIONS or words & {'approve', 'reject', 'authorize', 'release'}:
        return 'approve'
    if name in {'generate_pdf'} or words & {'export', 'download'}:
        return 'export'
    if name == 'generate_upload_url' or {'presigned', 'upload'}.issubset(words):
        return 'create'
    if method in {'GET', 'HEAD'}:
        return 'read'
    if name == 'save_output':
        return 'create'
    if name in READ_OPERATIONS or words & {'preview', 'search', 'lookup'}:
        return 'read'
    if name in UPDATE_OPERATIONS or words & UPDATE_OPERATIONS:
        return 'update'
    if method == 'POST' and getattr(view, 'action', None) not in {None, '', 'create'}:
        # Unknown custom writes must be classified before they can ship.
        return 'create' if name in CREATE_OPERATIONS else None
    return {'POST': 'create', 'PUT': 'update', 'PATCH': 'update', 'DELETE': 'delete'}.get(method)


def module_action_allowed(user, module_code, action, *, include_executive_tabs=True):
    """Effective action grants; user denies win, including over super-admin.

    Module membership normally comes from an active, time-bounded role.
    Executive tab grants additionally supply entry to that read-only workspace;
    they do not supply source-module permissions. Individual denies always win.
    """
    from .models import Module, Permission, RoleModule, RolePermission, UserProfile
    from .rbac_config import is_module_enabled
    if not user or not user.is_authenticated or not user.is_active:
        return False
    try:
        profile = user.rbac_profile
    except UserProfile.DoesNotExist:
        return False
    if profile.is_deleted or profile.status != 'active' or (
        profile.locked_until and profile.locked_until > timezone.now()
    ):
        return False
    if not is_module_enabled(module_code) or not Module.objects.filter(code=module_code, is_active=True).exists():
        return False
    roles = list(profile._effective_roles())
    role_ids = [pk for pk, code in roles]
    super_admin = user.is_superuser or any(code == 'super_admin' for pk, code in roles)
    if include_executive_tabs and module_code == 'executive_dashboard' and action == 'read':
        from apps.dashboard.executive_access import has_tab_grant
        if has_tab_grant(profile):
            # Explicit read denial still wins over a tab grant.
            return not profile.permission_overrides.filter(
                permission__module__code=module_code, permission__action='read',
                permission__is_active=True, allowed=False,
            ).exists()
    # Role must grant the module.
    if not super_admin and not RoleModule.objects.filter(module__code=module_code, role_id__in=role_ids).exists():
        return False
    definitions = set(Permission.objects.filter(module__code=module_code, is_active=True, action=action).values_list('pk', flat=True))
    if not definitions:
        return False
    overrides = dict(profile.permission_overrides.filter(permission_id__in=definitions).values_list('permission_id', 'allowed'))
    if False in overrides.values():
        return False
    if super_admin:
        return True
    allowed = {pk for pk, granted in overrides.items() if granted}
    allowed.update(RolePermission.objects.filter(role_id__in=role_ids, permission_id__in=definitions).values_list('permission_id', flat=True))
    # Full-cell semantics: every permission definition for (module, action) must
    # be granted. A partial selection is not a full grant.
    return definitions.issubset(allowed)


def request_action_allowed(request, module, action):
    """Reuse duplicate gates within one HTTP request, never across requests."""
    from rest_framework.request import Request
    if not isinstance(request, Request):
        return module_action_allowed(request.user, module, action)
    if not hasattr(request, '_module_action_decisions'):
        request._module_action_decisions = {}
    key = (request.user.pk, module, action)
    if key not in request._module_action_decisions:
        view = (getattr(request, 'parser_context', None) or {}).get('view')
        offboarding_case_delete = bool(
            action == 'delete' and view is not None
            and view.__class__.__module__ == 'apps.onboarding.views'
            and view.__class__.__name__ == 'OffboardingRecordViewSet'
            and getattr(view, 'action', '') == 'destroy'
        )
        if module == 'hr_onboarding' and (is_onboarding_request(request, view) or offboarding_case_delete):
            from apps.onboarding.rbac import onboarding_action_allowed
            request._module_action_decisions[key] = onboarding_action_allowed(request.user, action)
        else:
            request._module_action_decisions[key] = module_action_allowed(request.user, module, action)
    return request._module_action_decisions[key]


def record_workflow_not_denied(user, module, action):
    """Additional guard only; the original record-assignment check must run."""
    from .models import Module, UserProfile
    from .rbac_config import is_module_enabled
    if not user or not user.is_authenticated or not user.is_active:
        return False
    try:
        profile = user.rbac_profile
    except UserProfile.DoesNotExist:
        return False
    if profile.is_deleted or profile.status != 'active' or (profile.locked_until and profile.locked_until > timezone.now()):
        return False
    return (is_module_enabled(module) and Module.objects.filter(code=module, is_active=True).exists()
            and not profile.permission_overrides.filter(allowed=False, permission__module__code=module,
                                                       permission__action=action, permission__is_active=True).exists())


def effective_action_map(profile):
    """Batched current-user UI policy, with the same complete-cell semantics."""
    from collections import defaultdict
    from .models import Permission
    if profile.is_deleted or profile.status != 'active' or not profile.user.is_active or (
        profile.locked_until and profile.locked_until > timezone.now()
    ):
        return {}
    effective = {permission.pk for permission in profile.get_all_permissions()}
    grouped = defaultdict(set)
    for pk, code, action in Permission.objects.filter(is_active=True, module__is_active=True).values_list('pk', 'module__code', 'action'):
        grouped[(code, action)].add(pk)
    result = defaultdict(list)
    for (code, action), ids in grouped.items():
        if ids.issubset(effective):
            result[code].append(action)
    if module_action_allowed(profile.user, 'executive_dashboard', 'read'):
        if 'read' not in result['executive_dashboard']:
            result['executive_dashboard'].append('read')
    elif 'executive_dashboard' in result:
        result['executive_dashboard'] = [action for action in result['executive_dashboard'] if action != 'read']
        if not result['executive_dashboard']:
            del result['executive_dashboard']
    return dict(result)


def request_module(request, view):
    """Resolve registered service subdivisions before any broad module alias."""
    from .service_catalogue import required_service
    from .rbac_config import ALL_MODULES_CATALOGUE
    if view.__class__.__module__ == 'apps.procurement.views' and view.__class__.__name__ == 'PurchaseRequisitionViewSet' and getattr(view, 'action', '') in {'convert_to_po', 'link_purchase_order'}:
        return 'procurement_orders'
    match = getattr(request, 'resolver_match', None)
    module = route_module(getattr(request, 'path', ''), (match.kwargs.get('format') if match else None))
    specific = required_service(view)
    return specific if specific in {row['code'] for row in ALL_MODULES_CATALOGUE} else module or specific


def additional_actions(request):
    """Approval and download flags must not tunnel through generic write APIs."""
    actions = set()
    if request.method not in {'POST', 'PUT', 'PATCH'}:
        return actions
    data = request.data
    view = (getattr(request, 'parser_context', None) or {}).get('view')
    if (
        view is not None
        and (view.__class__.__module__, view.__class__.__name__)
        == ('apps.procurement.views', 'PurchaseRequisitionViewSet')
        and getattr(view, 'action', '') == 'source_approvals'
        and isinstance(data, dict)
    ):
        # This exact action compares the snapshot with locked saved evidence;
        # it never accepts its status as a proposed decision. Continue scanning
        # every other payload field and every other endpoint normally.
        data = {key: value for key, value in data.items() if key != 'expected_row'}
    if (
        view is not None
        and (view.__class__.__module__, view.__class__.__name__)
        == ('apps.procurement.views', 'PurchaseRequisitionViewSet')
        and getattr(view, 'action', '') in {'update', 'partial_update'}
        and isinstance(data, dict)
    ):
        # The PR serializer keeps saved decisions under a row lock and strips
        # incoming workflow state. Repeating that history in an edit is not an
        # approval command. Direct decision fields and explicit commands still
        # pass through the normal checks below.
        data = {key: value for key, value in data.items() if key != 'approval_workflow_config'}
        metadata = data.get('price_remarks_data')
        if isinstance(metadata, dict):
            protected = set(view.get_serializer_class().SOURCE_METADATA_FIELDS)
            data['price_remarks_data'] = {key: value for key, value in metadata.items() if key not in protected}
    def inspect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                approval_field = key in {'status', 'approval', 'decision', 'stage'} or key.endswith('_status')
                if approval_field and isinstance(item, str):
                    if item.strip().lower() in {'approved', 'approve', 'rejected', 'reject', 'not_approved', 'declined', 'released', 'authorized', 'paid'}:
                        actions.add('approve')
                if key in {'approved', 'is_approved', 'rejected', 'is_rejected'} and str(item).strip().lower() in {'true', '1', 'yes', 'on'}:
                    actions.add('approve')
                if key == 'download' and str(item).strip().lower() in {'true', '1', 'yes', 'on'}:
                    actions.add('export')
                if isinstance(item, (dict, list)):
                    inspect(item)
        elif isinstance(value, list):
            for item in value:
                inspect(item)
    inspect(data)
    if str(request.query_params.get('download', '')).strip().lower() in {'true', '1', 'yes', 'on'}:
        actions.add('export')
    return actions


def resource_modules(request, view, default):
    """Resolve list subdivisions from stored resources, not a spoofable query.

An unfiltered mixed-list read/export requires access to all returned list types.
For updates, both the stored and proposed types must be authorized.
"""
    if view.__class__.__name__ != 'EngineeringListItemViewSet':
        return {default}
    from . import action_resources
    return action_resources.engineering_list_modules(request, view, default)
