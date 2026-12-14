import logging

from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.apps import apps
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from apps.core.cors_test_views import CorsTestView, cors_health_check, railway_health_check
from apps.core.health_check import comprehensive_health_check, database_connectivity_check
from django.http import HttpResponse, JsonResponse
from django.db import connection
from django.core.exceptions import ImproperlyConfigured

# Import PID analysis models and services for export functionality
from apps.pid_analysis.models import PIDDrawing
from apps.pid_analysis.export_service import PIDReportExportService

# Import feature registry views
from apps.api.feature_views import list_features, get_feature, get_categories, get_navigation
logger = logging.getLogger(__name__)


def is_app_installed(app_label):
    """Check if a Django app is installed - for safe URL inclusion"""
    return apps.is_installed(app_label)


def railway_diagnostic_health_check(request):
    """Public readiness check: pass/fail states only.

    Settings, hosts, environment variable names and exception text are not
    returned publicly; administrators use /api/v1/system-health/.
    """
    status = {
        'status': 'healthy',
        'checks': {}
    }

    # Check database connection
    try:
        connection.ensure_connection()
        status['checks']['database'] = 'OK'
    except Exception:
        logger.exception('Readiness check: database unavailable')
        status['checks']['database'] = 'ERROR'
        status['status'] = 'unhealthy'

    # Check static files
    try:
        from django.contrib.staticfiles.storage import staticfiles_storage
        staticfiles_storage.exists('admin/css/base.css')
        status['checks']['static_files'] = 'OK'
    except Exception:
        status['checks']['static_files'] = 'WARNING'

    # Return 200 for degraded (local dev) or healthy, only 503 for unhealthy
    response_status = 503 if status['status'] == 'unhealthy' else 200
    return JsonResponse(status, status=response_status)


def pid_export_view(request, pk):
    """Plain Django view for export - no DRF decorators"""
    
    logger.debug(f"\n{'='*60}")
    logger.debug(f"[PID EXPORT] Request received!")
    logger.debug(f"[PID EXPORT] PK: {pk}")
    logger.debug(f"[PID EXPORT] Method: {request.method}")
    logger.debug(f"[PID EXPORT] Path: {request.path}")
    logger.debug(f"{'='*60}\n")
    
    try:
        drawing = PIDDrawing.objects.get(id=pk)
        logger.debug(f"[PID EXPORT] Drawing found: {drawing.drawing_number}")
    except PIDDrawing.DoesNotExist:
        return HttpResponse('{"error": "Drawing not found"}', status=404, content_type='application/json')
    
    if not hasattr(drawing, 'analysis_report'):
        return HttpResponse('{"error": "No analysis report"}', status=404, content_type='application/json')
    
    export_format = request.GET.get('format', 'pdf')
    logger.debug(f"[PID EXPORT] Format: {export_format}")
    
    export_service = PIDReportExportService()
    
    try:
        if export_format == 'pdf':
            return export_service.export_pdf(drawing)
        elif export_format == 'excel':
            return export_service.export_excel(drawing)
        elif export_format == 'csv':
            return export_service.export_csv(drawing)
        else:
            return HttpResponse('{"error": "Invalid format"}', status=400, content_type='application/json')
    except Exception as e:
        logger.debug(f"[PID EXPORT ERROR] {str(e)}")
        import traceback
        traceback.print_exc()
        return HttpResponse(f'{{"error": "{str(e)}"}}', status=500, content_type='application/json')

urlpatterns = [
    path('admin/', admin.site.urls),
    
    # Railway Health Checks
    path('api/v1/health/', railway_health_check, name='railway-health'),
    path('api/v1/health/diagnostic/', railway_diagnostic_health_check, name='railway-diagnostic'),
    
    # Comprehensive System Health Checks
    path('api/v1/system-health/', comprehensive_health_check, name='system-health'),
    path('api/v1/database-check/', database_connectivity_check, name='database-check'),
    path('health/', railway_diagnostic_health_check, name='health-check'),  # Alternative endpoint
    
    # CORS diagnostic endpoints (no auth required)
    path('api/v1/cors-test/', CorsTestView.as_view(), name='cors-test'),
    path('api/v1/cors/health/', cors_health_check, name='cors-health'),
    
    # Feature Registry API (Dynamic Feature Discovery)
    path('api/v1/features/', list_features, name='list-features'),
    path('api/v1/features/<str:feature_id>/', get_feature, name='get-feature'),
    path('api/v1/features/meta/categories/', get_categories, name='feature-categories'),
    path('api/v1/features/meta/navigation/', get_navigation, name='feature-navigation'),
    
    # API endpoints - Core
    path('api/v1/', include('apps.api.urls')),
    # path('api/v1/core/', include('apps.core.urls')),  # REMOVED: Duplicate - already included via apps.api.urls
    path('api/v1/rbac/', include('apps.rbac.urls')),
    path('api/v1/enterprise/', include('apps.enterprise.urls')),  # Team & Enterprise tiers
    path('api/v1/users/', include('apps.users.urls')),  # User management endpoints
    path('api/v1/hr/', include('apps.hr_core.urls')),  # Canonical employee master + shared HR workflows
    path('api/v1/candidate-forms/', include('apps.hr_core.candidate_form_urls')),
    path('api/v1/timesheet/', include('apps.timesheet.urls')),  # Time Sheet Analytics (SQL Server)
    path('api/v1/enquiry/', include('apps.core.urls_enquiry')),  # Public enquiry endpoint
    
    # API endpoints - Features (Plugin Architecture)
    path('api/v1/pid/', include('apps.pid_analysis.urls')),
    path('api/v1/pfd/', include('apps.pfd_converter.urls')),
    path('api/v1/crs/', include('apps.crs.urls')),
    path('api/v1/finance/', include('apps.finance.urls')),  # Finance Invoice Automation
    path('api/v1/payroll/', include('apps.payroll.urls')),  # Payroll Intelligence Platform
    path('api/v1/payroll-engine/', include('apps.payroll_engine.urls')),  # Payroll Engine — monthly automation
    path('api/v1/onboarding/', include('apps.onboarding.urls')),  # Onboarding & Offboarding — employee lifecycle management
    path('api/v1/site-visits/', include('apps.site_visits.urls')),  # Site Visit Tracking — GPS attendance for off-site engineers
    path('api/v1/invoice-tracker/', include('apps.invoice_tracker.urls')),  # Invoice Tracker (A/R) — Excel-driven + S3 attachments
    path('api/v1/designiq/', include('apps.designiq.urls')),  # DesignIQ - AI Design Intelligence
    path('api/v1/process-datasheet/', include('apps.process_datasheet.urls')),  # Process Datasheet
    path('api/v1/electrical-datasheet/', include('apps.electrical_datasheet.urls')),  # Electrical Datasheet with Transformer & Switchgear
    path('api/v1/electrical-checklist/', include('apps.electrical_checklist.urls')),  # Electrical Checklist - OCR Extraction (Tesseract/EasyOCR)
    path('api/v1/usage/', include('apps.usage_tracking.urls')),  # Usage Tracking & Internal Analytics
    path('api/v1/instrument-tools/', include('apps.instrument_tools.urls')),  # Instrument Tools — IO List / Cable Block / Cable Schedule
    path('api/v1/instrument-io-workflow/', include('apps.instrument_io_workflow.urls')),  # CRS-style multi-revision IO List documents
    path('api/v1/valve-mto/', include('apps.valve_mto.urls')),  # Valve MTO — server-side project/row persistence
    path('api/v1/engineering/piping/critical-line-list/', include('apps.critical_line_list.urls')),  # Critical Line List — per-project DB/S3 persistence
    path('api/v1/electrical-comparison/', include('apps.electrical_comparison.urls')),  # Electrical Comparison — P&ID electrical tag vs Equipment/Load List comparison
    path('api/v1/marketing-analytics/', include('apps.marketing_analytics.urls')),  # GA4 Real-time
    path('api/v1/projects/', include('apps.core.project_urls')),
    path('api/v1/ai-workspaces/', include('apps.core.ai_workspace_urls')),
    path('api/v1/project-control/', include('apps.project_control.urls')),  # Project Management — cost dashboards, estimates, documents
    path('api/v1/file-replica/', include('apps.file_replica.urls')),
    path('api/v1/ai-budgets/', include('apps.ai_budget.urls')),
    path('api/v1/planning-intelligence/', include('apps.planning_intelligence.urls')),  # RADAI Project Planning Application
    path('api/v1/dashboard/', include('apps.dashboard.urls')),  # Personal Dashboard — role-scoped bundles + AI insights
]

# ✨ SMART URL LOADING - Conditionally include optional app URLs
if is_app_installed('apps.qhse'):
    for area in ('detailed', 'quality', 'health-safety', 'environmental', 'energy'):
        urlpatterns.append(path(f'api/v1/qhse/areas/{area}/', include(('apps.qhse.urls', 'qhse'), namespace=f'qhse-{area}')))
    urlpatterns.append(path('api/v1/qhse/', include('apps.qhse.urls')))
    logger.debug("[URL] ✅ QHSE URLs registered")

if is_app_installed('apps.procurement'):
    urlpatterns.append(path('api/v1/procurement/', include('apps.procurement.urls')))
    logger.debug("[URL] ✅ Procurement URLs registered")

if is_app_installed('apps.notifications'):
    urlpatterns.append(path('api/v1/notifications/', include('apps.notifications.urls')))
    logger.debug("[URL] ✅ Notifications URLs registered")

if is_app_installed('apps.activity'):
    urlpatterns.append(path('api/v1/activity/', include('apps.activity.urls')))
    logger.debug("[URL] ✅ Activity URLs registered")

if is_app_installed('apps.sales'):
    urlpatterns.append(path('api/v1/sales/', include('apps.sales.urls')))
    logger.debug("[URL] ✅ Sales URLs registered")

if is_app_installed('apps.wrench_integration'):
    urlpatterns.append(path('api/v1/wrench/', include('apps.wrench_integration.urls')))
    logger.debug("[URL] ✅ Wrench Integration URLs registered")

# Data Mining Platform — AI-powered data integration with Wrench
if is_app_installed('apps.data_mining'):
    urlpatterns.append(path('api/v1/data-mining/', include('apps.data_mining.urls')))
    logger.debug("[URL] ✅ Data Mining Platform URLs registered")

# P&ID Verification V1 — analysis pipeline removed (app being redesigned from
# scratch). Only the shared projects-registry endpoints remain mounted, because
# P&ID Checker V2 consumes them via frontend pidProjectsService.js.
# See docs/pidv1-removal-inventory.md §4.
if is_app_installed('apps.pid_verification'):
    urlpatterns.append(path('api/v1/pid-verification/', include('apps.pid_verification.urls')))
    logger.debug("[URL] ✅ P&ID Projects Registry URLs registered (V1 pipeline removed)")

# P&ID Verification V2 — Re-enabled with isolated database and V2 endpoints
if is_app_installed('apps.pid_verification_v2'):
    urlpatterns.append(path('api/v2/pid-verification/', include('apps.pid_verification_v2.urls')))
    logger.debug("[URL] ✅ P&ID Verification V2 URLs registered")

# P&ID Checker V2 — new minimal scaffold (isolated DB, empty starting point)
if is_app_installed('apps.pid_checker_v2'):
    urlpatterns.append(path('api/v1/pid-checker-v2/', include('apps.pid_checker_v2.urls')))
    logger.debug("[URL] ✅ P&ID Checker V2 URLs registered")

# SLD Verification — electrical single line diagram quality checker
if is_app_installed('apps.sld_verification'):
    urlpatterns.append(path('api/v1/sld-verification/', include('apps.sld_verification.urls')))
    logger.debug("[URL] ✅ SLD Verification URLs registered")

# SLD Checker backend retired (design-only direction, 02 Nov 2026): the
# /api/v1/sld-checker/ URLs are no longer served. The app folder, models and
# migrations stay in place — see docs/sld-checker-removal.md.

# PFD Quality Checker — deterministic rule engine
if is_app_installed('apps.pfd_quality'):
    urlpatterns.append(path('api/v1/pfd-quality/', include('apps.pfd_quality.urls')))
    logger.debug("[URL] ✅ PFD Quality URLs registered")

# Cross Recommendation Bridge — PID ↔ PFD smart suggestions
if is_app_installed('apps.cross_recommendation'):
    urlpatterns.append(path('api/v1/cross-recommendation/', include('apps.cross_recommendation.urls')))

# Non-TEFF Metadata Extractor — multi-format document metadata extraction
if is_app_installed('apps.non_teff_metadata'):
    urlpatterns.append(path('api/v1/non-teff/', include('apps.non_teff_metadata.urls')))
    logger.debug("[URL] ✅ Cross Recommendation URLs registered")

# Spec Customization — Paper Spec PDF extraction (Piping Classes)
if is_app_installed('apps.spec_customization'):
    urlpatterns.append(path('api/v1/spec-customization/', include('apps.spec_customization.urls')))
    logger.debug("[URL] ✅ Spec Customization URLs registered")

# Project Organizer — shared, cross-tool project registry (additive)
if is_app_installed('apps.project_organizer'):
    urlpatterns.append(path('api/v1/project-organizer/', include('apps.project_organizer.urls')))
    logger.debug("[URL] ✅ Project Organizer URLs registered")

# Valve Standards Reference — ASME B16.34 pressure/wall-thickness/material DB
if is_app_installed('apps.valve_standards'):
    urlpatterns.append(path('api/v1/valve-standards/', include('apps.valve_standards.urls')))
    logger.debug("[URL] ✅ Valve Standards Reference URLs registered")

# MLflow Model Orchestration API (DISABLED - not in use)
# urlpatterns.extend([
#     path('api/v1/mlflow/', include('apps.mlflow_integration.urls')),
# ])

urlpatterns.extend([
    # Add new feature URLs here - no routing changes needed!
    
    # API Documentation
    path('api/schema/', SpectacularAPIView.as_view(), name='schema'),
    path('api/docs/', SpectacularSwaggerView.as_view(url_name='swagger-ui'),  name='swagger-ui'),
])

# Serve media files whenever they're actually on local disk (dev, or any
# deployment running with USE_S3=False) — gating this on DEBUG alone left
# every locally-stored upload (e.g. legend symbol pictures) 404ing in any
# non-DEBUG environment that isn't using S3, since nothing else serves
# MEDIA_URL in that case (WhiteNoise only covers STATIC_URL).
#
# NOTE: django.conf.urls.static.static() has its own hardcoded
# `if not settings.DEBUG: return []` guard baked into Django itself, so it
# can't be used here even wrapped in our own condition — it silently
# no-ops whenever DEBUG=False regardless of what triggered the call. Using
# django.views.static.serve directly bypasses that shortcut's restriction.
#
# V-05: sensitive document stores (apps.core.private_media) are served only
# with a valid, unexpired signature for that exact path. Signatures are issued
# by SignedFileSystemStorage.url() from record-scoped APIs — the local
# equivalent of private S3 objects with presigned URLs.
def serve_public_media(request, path, document_root=None, show_indexes=False):
    from django.http import Http404
    from django.views.static import serve
    from apps.core.private_media import is_private, normalize, signature_valid
    private = is_private(path) or is_private(path + '/')
    if private and not (is_private(path) and signature_valid(
            normalize(path), request.GET.get('exp'), request.GET.get('sig'))):
        raise Http404()
    response = serve(request, path, document_root=document_root, show_indexes=show_indexes)
    if private:
        response['Cache-Control'] = 'private, max-age=600'
        response['X-Content-Type-Options'] = 'nosniff'
        response['Referrer-Policy'] = 'no-referrer'
    return response


from urllib.parse import urlsplit
if ((settings.DEBUG or not getattr(settings, 'USE_S3', False))
        and settings.MEDIA_URL and not urlsplit(settings.MEDIA_URL).netloc):
    from django.urls import re_path
    urlpatterns += [
        re_path(r'^%s(?P<path>.*)$' % settings.MEDIA_URL.lstrip('/'), serve_public_media,
                {'document_root': settings.MEDIA_ROOT}),
    ]

# Add module/action enforcement without replacing existing view/object policies.
from apps.rbac.route_guard import secure_module_endpoints
secure_module_endpoints(urlpatterns)
