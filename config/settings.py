"""
Django settings for AIFlow project.
Smart configuration using environment variables for security and flexibility.
Aligned with centralized environment configuration (9-3-26 commit).
"""

import logging

import os
from pathlib import Path
from urllib.parse import quote
from decouple import config
import dj_database_url
logger = logging.getLogger(__name__)

# Build paths inside the project
BASE_DIR = Path(__file__).resolve().parent.parent

# Browser Push API. Keys are deployment secrets; the private key is never
# returned to clients.
WEB_PUSH_VAPID_PUBLIC_KEY = config('WEB_PUSH_VAPID_PUBLIC_KEY', default='')
WEB_PUSH_VAPID_PRIVATE_KEY = config('WEB_PUSH_VAPID_PRIVATE_KEY', default='')
WEB_PUSH_VAPID_SUBJECT = config('WEB_PUSH_VAPID_SUBJECT', default='mailto:it@radai.ae')

# ============================================
# SOFT-CODED CENTRALIZED CONFIGURATION
# ============================================
# Import centralized environment configuration for alignment
try:
    from config.environment_config import (
        config as env_config,
        get_environment,
        get_cors_origins,
        get_csrf_origins,
        get_database_url as get_centralized_db_url,
    )
    CENTRALIZED_CONFIG_AVAILABLE = True
    logger.debug(f"[CONFIG] [OK] Centralized configuration loaded")
except ImportError as e:
    logger.debug(f"[CONFIG] [WARNING] Centralized configuration not available: {e}")
    CENTRALIZED_CONFIG_AVAILABLE = False
    env_config = None
    get_environment = lambda: 'local'
    get_cors_origins = lambda: []
    get_csrf_origins = lambda: []
    get_centralized_db_url = lambda: None
# ============================================

# Helper function to safely cast config values, handling empty strings
def safe_cast_int(value, default):
    """Safely cast to int, returning default if value is empty or invalid"""
    if not value or value == '':
        return default
    try:
        return int(value)
    except (ValueError, TypeError):
        return default

def safe_cast_bool(value, default):
    """Safely cast to bool, returning default if value is empty or invalid"""
    if not value or value == '':
        return default
    if isinstance(value, bool):
        return value
    return str(value).lower() in ('true', '1', 'yes', 'on')

def app_exists(app_path):
    """
    Check if a Django app exists before loading it.
    Prevents ModuleNotFoundError during deployment.
    
    Args:
        app_path (str): Django app path (e.g., 'apps.ml_detection')
    
    Returns:
        bool: True if app directory exists with __init__.py
    """
    try:
        # Convert app path to file system path
        # e.g., 'apps.ml_detection' -> BASE_DIR/apps/ml_detection
        parts = app_path.split('.')
        app_dir = BASE_DIR.joinpath(*parts)
        
        # Check if directory exists and has __init__.py
        return app_dir.is_dir() and app_dir.joinpath('__init__.py').exists()
    except Exception as e:
        logger.debug(f"[WARNING] Could not check app existence for '{app_path}': {e}")
        return False

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = config('SECRET_KEY', default='django-insecure-change-this-in-production')

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = safe_cast_bool(config('DEBUG', default='False'), False)

# Validate SECRET_KEY in production (after DEBUG is defined)
if not DEBUG and SECRET_KEY == 'django-insecure-change-this-in-production':
    logger.debug("\n" + "="*70)
    logger.debug("🚨 SECURITY WARNING: Using default SECRET_KEY in production!")
    logger.debug("="*70)
    logger.debug("Set SECRET_KEY environment variable in Railway:")
    logger.debug("  1. Go to Railway → aiflowbackend-production → Variables")
    logger.debug("  2. Add: SECRET_KEY = <random-50-character-string>")
    logger.debug("")
    logger.debug("Generate a secure key with:")
    logger.debug("  python -c \"from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())\"")
    logger.debug("="*70 + "\n")

# ================================================================
# BYOK (Bring Your Own Key) ENCRYPTION KEY
# ================================================================
# Used to encrypt user-provided API keys (OpenAI, Claude) stored in project metadata.
# Must be a valid Fernet key (32 url-safe base64-encoded bytes).
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
# CRITICAL: Store in environment variables, never commit to version control.
BYOK_ENCRYPTION_KEY = config('BYOK_ENCRYPTION_KEY', default=None)
if BYOK_ENCRYPTION_KEY:
    BYOK_ENCRYPTION_KEY = BYOK_ENCRYPTION_KEY.encode() if isinstance(BYOK_ENCRYPTION_KEY, str) else BYOK_ENCRYPTION_KEY
else:
    logger.debug("[WARNING] BYOK_ENCRYPTION_KEY not set — planning BYOK uses legacy SECRET_KEY compatibility mode.")

PLANNING_INTEGRATION_ENCRYPTION_KEY = config('PLANNING_INTEGRATION_ENCRYPTION_KEY', default=None)
# Central AI credentials use dedicated encryption material. An explicitly
# configured BYOK key remains compatible; this registry never uses SECRET_KEY.
AI_CREDENTIAL_ENCRYPTION_KEY = config('AI_CREDENTIAL_ENCRYPTION_KEY', default=None)

# ================================================================
# USER MANAGEMENT SECURITY SETTINGS
# ================================================================
# Default password for admin-initiated password resets
# This password should be changed by users on first login
DEFAULT_USER_PASSWORD = config('DEFAULT_USER_PASSWORD', default='Rejlers@123')

# Railway-friendly ALLOWED_HOSTS configuration (SOFT-CODED)
try:
    # SOFT-CODED: Try to use centralized configuration first
    if CENTRALIZED_CONFIG_AVAILABLE:
        backend_config = env_config.get_backend_config()
        ALLOWED_HOSTS = backend_config.get('allowed_hosts', ['*'])
        logger.debug(f"[DJANGO] ✅ Using ALLOWED_HOSTS from centralized config: {ALLOWED_HOSTS}")
    else:
        # Fallback to environment variable
        ALLOWED_HOSTS_ENV = config('ALLOWED_HOSTS', default='*')  # Allow all by default for Railway
        if ALLOWED_HOSTS_ENV == '*':
            ALLOWED_HOSTS = ['*']
        else:
            ALLOWED_HOSTS = [s.strip() for s in ALLOWED_HOSTS_ENV.split(',')]

        # Add Railway domain automatically
        RAILWAY_STATIC_URL = config('RAILWAY_STATIC_URL', default='')
        if RAILWAY_STATIC_URL:
            railway_domain = RAILWAY_STATIC_URL.replace('https://', '').replace('http://', '')
            if railway_domain and railway_domain not in ALLOWED_HOSTS and '*' not in ALLOWED_HOSTS:
                ALLOWED_HOSTS.append(railway_domain)

        # Add .railway.app domains if not using wildcard
        if '*' not in ALLOWED_HOSTS and not any(host.endswith('.railway.app') for host in ALLOWED_HOSTS):
            ALLOWED_HOSTS.append('.railway.app')
        
        logger.debug(f"[DJANGO] ALLOWED_HOSTS: {ALLOWED_HOSTS}")
except Exception as e:
    logger.debug(f"[ERROR] ALLOWED_HOSTS configuration failed: {e}")
    # Fallback to allow all hosts to prevent 500 error
    ALLOWED_HOSTS = ['*']

# Application definition
INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    
    # Third-party apps
    'rest_framework',
    'corsheaders',
    'drf_spectacular',  # API documentation
    'channels',  # Django Channels for WebSocket support
    
    # Local apps - Core
    'apps.core',
    'apps.users',
    'apps.api',
    'apps.rbac',
    'apps.hr_core',  # HR Core - Unified Employee Master System (Phase 1: Parallel to existing tables)
    'apps.enterprise',  # Team & Enterprise tiers: teams, org governance policy, audit (on by default; set ENABLE_ENTERPRISE_TEAMS=false to disable)
    
    # Local apps - Features (Plugin Architecture)
    'apps.pid_analysis',
    'apps.pfd',  # PFD Project Management - Reference Documents & Verification
    'apps.pfd_converter',
    'apps.crs',
    'apps.finance',  # Finance Invoice Automation
    'apps.sales',  # Sales Management - CRM, Pipeline, AI-Powered Insights
    'apps.designiq',  # DesignIQ - AI-Powered Engineering Design Intelligence
    'apps.procurement',  # Procurement Management - Vendor & PO Tracking
    'apps.notifications',  # Notification System - Multi-Channel Alerts & Email
    'apps.process_datasheet',  # Process Datasheet - AI-Powered Equipment Datasheet Generation
    # SOFT-CODED: Electrical Datasheet - RE-ENABLED
    'apps.electrical_datasheet',  # Electrical Datasheet - Transformer & Switchgear Technical Data Sheets
    'apps.electrical_checklist',  # Electrical Checklist - OCR-Powered Inspection Checklist Extraction (FREE: Tesseract/EasyOCR)
    'apps.usage_tracking',  # Usage Tracking & Metering - Internal Analytics Dashboard
    'apps.wrench_integration',  # Wrench Project Platform Integration
    'apps.data_mining',  # Data Mining Platform - AI-Powered Data Integration & Transformation (Tableau Prep-style)
    'apps.pid_verification',   # P&ID Quality Checker — deterministic rule engine (V1)
    'apps.pid_verification_v2', # P&ID Quality Checker V2 — duplicate of V1 with isolated database
    'apps.pid_checker_v2',      # P&ID Checker V2 — new minimal scaffold (isolated DB, empty starting point)
    'apps.sld_verification',   # SLD Quality Checker — electrical single line diagram verification
    'apps.pfd_quality',          # PFD Quality Checker — deterministic rule engine
    'apps.cross_recommendation', # Cross PID/PFD recommendation bridge
    'apps.non_teff_metadata',     # Non-TEFF Metadata Extractor — multi-format document metadata extraction
    'apps.instrument_tools',     # Instrument Tools — IO List / Cable Block Diagram / Cable Schedule (Generator + QC)
    'apps.instrument_io_workflow',  # Instrument IO List Workflow — CRS-style multi-revision IO List doc handling
    'apps.valve_mto',            # Valve MTO — server-side persistence for the Piping Valve MTO workspace
    'apps.critical_line_list',   # Critical Line List — per-project CLL workspace persistence (DB or S3)
    'apps.electrical_comparison', # Electrical Comparison — P&ID electrical tag vs Equipment/Load List comparison
    'apps.sld_checker',           # SLD Checker — reads electrical_comparison results, writes only its own tables
    'apps.spec_customization',   # Spec Customization — Paper Spec PDF extraction (Piping Classes)
    'apps.project_organizer',    # Project Organizer — shared, cross-tool project registry (additive)
    'apps.valve_standards',      # Valve Standards Reference — ASME B16.34 pressure/wall-thickness/material DB
    'apps.marketing_analytics',  # Marketing Analytics — Google Analytics (GA4) real-time dashboard widget
    'apps.timesheet',            # Time Sheet Analytics — SQL Server attendance integration
    'apps.project_control',      # Project Management — phased cost dashboards, estimates, documents, AI take-off (stubbed)
    'apps.file_replica',         # Office file server catalogue, private replicas, and reviewed extraction
    'apps.invoice_tracker',      # Invoice Tracker — Accounts Receivable register (external + internal) + Excel import + S3 attachments
    'apps.payroll',              # Payroll Intelligence Platform — validation, audit alerts, project costing, AI insights, chatbot
    'apps.payroll_engine',       # Payroll Engine — fresh monthly payroll automation (Draft → HR → Finance → Released)
    'apps.onboarding',           # Onboarding & Offboarding — employee lifecycle management (joining, exit, equipment, documents)
    'apps.site_visits',          # Site Visit Tracking — GPS-based attendance for off-site engineers
    'apps.dashboard',             # Personal Dashboard — role-scoped data bundles + AI insights
    'apps.portfolio',             # Dated POC workbook snapshots and SharePoint synchronization
    'apps.ai_budget',             # AI budgets (USD) per enterprise project, spend ledger, project-dedicated API keys
]

# ✨ SMART APP LOADING - Only load apps that exist (prevents deployment crashes)
OPTIONAL_APPS = [
    'apps.qhse',  # QHSE Management - Quality, Health, Safety, Environment
    'apps.ml_detection',  # ML Detection & Real-time Alerts
    'apps.activity',  # Real-time Activity Tracking
]

for app in OPTIONAL_APPS:
    if app_exists(app):
        INSTALLED_APPS.append(app)
        logger.debug(f"[OK] Loaded optional app: {app}")
    else:
        logger.debug(f"[WARNING] Skipped missing app: {app}")

# Add remaining apps
INSTALLED_APPS.extend([
    # WARNING CRITICAL: MLflow MUST STAY DISABLED for Railway
    # Enabling this will cause startup hangs (MLflow server not available)
    # 'apps.mlflow_integration',  # DO NOT UNCOMMENT
    
    # AWS S3 Storage (always include - it's in requirements.txt)
    'storages',
    'apps.planning_intelligence',
    # Add new features here - no core changes needed!
])

MIDDLEWARE = [
    # Must be first: normalise RFC-invalid Docker hostnames (underscores) before
    # CommonMiddleware's host-header validation runs. No-op in production (DEBUG=False).
    'apps.core.middleware.NormaliseDockerHostMiddleware',
    # CORS MUST be before SecurityMiddleware so CORS headers are added even when
    # SecurityMiddleware short-circuits the request (e.g. HTTPS enforcer redirects).
    'corsheaders.middleware.CorsMiddleware',
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'apps.rbac.middleware.LoginTrackingMiddleware',
    'apps.users.middleware.PasswordExpiryMiddleware',  # Password expiry checking
    'apps.rbac.middleware.RBACMiddleware',
    'apps.activity.tracker.ActivityMiddleware',  # Activity tracking middleware
    'apps.usage_tracking.middleware.UsageTrackingMiddleware',  # Usage metering - Internal Analytics
    'apps.core.middleware.ApiUsageLoggingMiddleware',  # Writes to api_usage_logs table
    'apps.ai_budget.middleware.ProjectChargingMiddleware',  # Charges AI calls to the request's enterprise project budget
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

# ==============================================================================
# HOST HEADER HANDLING (Fix for Docker internal hostnames in API responses)
# ==============================================================================
# When running in Docker, the request.get_host() may return 'backend:8000'
# which is not accessible from the browser. These settings ensure proper hostname.
USE_X_FORWARDED_HOST = True  # Use X-Forwarded-Host header if present
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')  # For HTTPS detection
# ==============================================================================

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.debug',
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'
ASGI_APPLICATION = 'config.asgi.application'

# ==============================================================================
# CHANNEL LAYERS CONFIGURATION (WebSocket support)
# ==============================================================================
# Redis-backed channel layer for Django Channels (WebSocket real-time features)
# Railway: Will use REDIS_URL if available, otherwise falls back to in-memory
# Docker: Uses redis:6379
# Fallback: In-memory channel layer (single-server only, no WebSocket persistence)

# Parse Redis configuration for Channel Layers
REDIS_URL_FOR_CHANNELS = config('REDIS_URL', default=None)

if REDIS_URL_FOR_CHANNELS:
    # Extract host and port from Redis URL for channels_redis
    # channels_redis expects (host, port) tuple, not full URL
    import re
    redis_match = re.match(r'redis://(?:([^:]+):([^@]+)@)?([^:]+):(\d+)', REDIS_URL_FOR_CHANNELS)
    if redis_match:
        redis_host = redis_match.group(3)
        redis_port = int(redis_match.group(4))
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels_redis.core.RedisChannelLayer',
                'CONFIG': {
                    'hosts': [(redis_host, redis_port)],
                    'capacity': 1500,
                    'expiry': 10,
                },
            },
        }
        logger.debug(f"[CHANNELS] OK Channel layer configured (URL-based): {redis_host}:{redis_port}")
    else:
        # Could not parse URL - use in-memory fallback
        logger.debug(f"[CHANNELS] WARNING  Could not parse REDIS_URL")
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels.layers.InMemoryChannelLayer',
            },
        }
        logger.debug(f"[CHANNELS] WARNING Using in-memory channels (single-server only)")
else:
    # Check if REDIS_HOST is configured
    REDIS_HOST_FOR_CHANNELS = config('REDIS_HOST', default=None)
    if REDIS_HOST_FOR_CHANNELS and REDIS_HOST_FOR_CHANNELS != 'None':
        # Docker Compose: host/port configuration
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels_redis.core.RedisChannelLayer',
                'CONFIG': {
                    'hosts': [(REDIS_HOST_FOR_CHANNELS, config('REDIS_PORT', default=6379, cast=int))],
                    'capacity': 1500,
                    'expiry': 10,
                },
            },
        }
        logger.debug(f"[CHANNELS] OK Channel layer configured (host-based): {REDIS_HOST_FOR_CHANNELS}:{config('REDIS_PORT', default=6379)}")
    else:
        # No Redis available - use in-memory channel layer
        CHANNEL_LAYERS = {
            'default': {
                'BACKEND': 'channels.layers.InMemoryChannelLayer',
            },
        }
        logger.debug(f"[CHANNELS] WARNING Using in-memory channels (Redis not configured)")
        logger.debug(f"[CHANNELS] Note: WebSockets limited to single server. Set REDIS_URL for multi-server support.")

# ==============================================================================
# End of Channel Layers Configuration
# ==============================================================================

# ============================================
# SMART DATABASE CONFIGURATION - SOFT CODED
# ============================================
# Environment-aware database configuration
# Supports: production, staging, development, testing
# SOFT-CODED: add new environments by editing _ENV_DB_MAP only
#
# SECURITY: All database credentials come from environment variables (.env file
# locally, Railway/Docker env vars in production). NEVER hardcode credentials
# here — settings.py is committed to git.
#
# Required env vars (set in backend/.env for local dev):
#   ENVIRONMENT             — one of: development | staging | preprod | production
#   LOCAL_DATABASE_URL      — your local pgAdmin DB (e.g. postgres://user:pw@localhost:5432/dbname)
#   TEST_DATABASE_URL       — Railway test/staging DB URL
#   PRODUCTION_DATABASE_URL — Railway production DB URL (production only; never set locally)
#
# Override precedence: DATABASE_URL > _ENV_DB_MAP[ENVIRONMENT] > LOCAL_DATABASE_URL
# Railway sets DATABASE_URL automatically — no extra config needed in production.

# Get environment type — override via ENVIRONMENT env var or .env file
ENVIRONMENT = config('ENVIRONMENT', default='development')

# ── Named database URL constants (loaded from env, never hardcoded) ──────────
LOCAL_DATABASE_URL      = config('LOCAL_DATABASE_URL',      default='')
TEST_DATABASE_URL       = config('TEST_DATABASE_URL',       default='')
PRODUCTION_DATABASE_URL = config('PRODUCTION_DATABASE_URL', default='')
PREPROD_DATABASE_URL    = TEST_DATABASE_URL  # backward-compat alias

# ── Soft-coded environment → database routing map ────────────────────────────
# To add a new environment: just add a key here; no other changes needed.
_ENV_DB_MAP = {
    'production':  PRODUCTION_DATABASE_URL,
    'prod':        PRODUCTION_DATABASE_URL,
    'staging':     TEST_DATABASE_URL,
    'preprod':     TEST_DATABASE_URL,
    # Local dev uses local pgAdmin DB by default; falls back to Railway test if not set
    'development': LOCAL_DATABASE_URL or TEST_DATABASE_URL,
    'dev':         LOCAL_DATABASE_URL or TEST_DATABASE_URL,
    'local':       LOCAL_DATABASE_URL or TEST_DATABASE_URL,
    'testing':     TEST_DATABASE_URL,
    'test':        TEST_DATABASE_URL,
}

_default_db_url = _ENV_DB_MAP.get(ENVIRONMENT.lower(), '')

# An explicitly defined but empty DATABASE_URL must not suppress the URL selected
# for the active environment. This commonly happens when a deployment variable is
# created before its Railway/Postgres reference is connected.
DATABASE_URL = config('DATABASE_URL', default='').strip() or _default_db_url.strip()

# Support deployments that expose PostgreSQL as discrete variables instead of a
# single URL. Railway/Postgres commonly uses PG* names, while Docker and older
# environments in this project use DB_* names.
if not DATABASE_URL:
    _db_host = config('DB_HOST', default='').strip() or config('PGHOST', default='').strip()
    _db_port = config('DB_PORT', default='').strip() or config('PGPORT', default='5432').strip()
    _db_name = config('DB_NAME', default='').strip() or config('PGDATABASE', default='').strip()
    _db_user = config('DB_USER', default='').strip() or config('PGUSER', default='').strip()
    _db_password = config('DB_PASSWORD', default='') or config('PGPASSWORD', default='')

    if all((_db_host, _db_name, _db_user, _db_password)):
        DATABASE_URL = (
            f"postgresql://{quote(_db_user, safe='')}:{quote(_db_password, safe='')}"
            f"@{_db_host}:{_db_port}/{quote(_db_name, safe='')}"
        )

# ── Soft-coded list of management commands that don't need a real database ───
# (collectstatic, makemessages, etc. are run during Docker build before any
# DB is attached — falling back to an in-memory sqlite avoids spurious build
# failures while still raising loudly for any DB-touching command at runtime.)
import sys as _sys
_DB_OPTIONAL_COMMANDS = {
    'collectstatic', 'compilemessages', 'makemessages',
    'check', 'help', 'version', '--version',
}
_running_db_optional = any(arg in _DB_OPTIONAL_COMMANDS for arg in _sys.argv)

if not DATABASE_URL:
    if _running_db_optional or config('DJANGO_SKIP_DB_CHECK', default=False, cast=bool):
        # Stub DB — never used for queries, just keeps Django settings importable
        # so build-time tasks (e.g. collectstatic) don't fail.
        DATABASE_URL = 'sqlite:///:memory:'
        logger.debug(f"[DJANGO] ⚠️  No DATABASE_URL configured — using in-memory sqlite stub "
              f"(safe for build-time '{' '.join(_sys.argv[1:2]) or 'startup'}' only)")
    else:
        raise RuntimeError(
            f"No database URL configured for ENVIRONMENT='{ENVIRONMENT}'. "
            f"Set DATABASE_URL or LOCAL_DATABASE_URL/TEST_DATABASE_URL/PRODUCTION_DATABASE_URL "
            f"in backend/.env. See backend/.env.example for template."
        )

_env_labels = {
    'production': '🏭 PRODUCTION',
    'prod':       '🏭 PRODUCTION',
    'staging':    '🚀 STAGING',
    'preprod':    '[PREPROD]',
    'development':'[DEVELOPMENT]',
    'dev':        '[DEVELOPMENT]',
    'local':      '[LOCAL]',
    'testing':    '[TESTING]',
    'test':       '[TESTING]',
}
logger.debug(f"[DJANGO] {_env_labels.get(ENVIRONMENT.lower(), f'[{ENVIRONMENT.upper()}]')} Environment")
logger.debug(f"[DJANGO] DB host: {DATABASE_URL.split('@')[-1]}")

# Parse database configuration
db_config = dj_database_url.parse(DATABASE_URL)

# Extended timeout configuration for Railway database (PostgreSQL only —
# these OPTIONS are passed verbatim to the driver, and sqlite3 rejects
# them with "Connection() takes at most 8 keyword arguments").
db_config['CONN_MAX_AGE'] = 600  # Keep connection alive for 10 minutes
if 'postgresql' in db_config.get('ENGINE', ''):
    db_config['OPTIONS'] = {
        'connect_timeout': 60,  # 60 seconds for initial connection
        'options': '-c statement_timeout=120000',  # 120 seconds for queries
        'keepalives': 1,
        'keepalives_idle': 60,
        'keepalives_interval': 10,
        'keepalives_count': 10
    }

# Dedicated test database name so `manage.py test` / pytest never touch the main DB
if ENVIRONMENT.lower() not in ('production', 'prod'):
    db_config['TEST'] = {'NAME': 'test_aiflow'}

DATABASES = {'default': db_config}
TEST_RUNNER = 'config.test_runner.NonInteractiveKeepDbRunner'

logger.debug(f"[DJANGO] DB: {db_config.get('HOST')}:{db_config.get('PORT')}")
logger.debug(f"[DJANGO] Timeouts: connect=60s, query=120s, keepalive=60s")

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

# Internationalization
LANGUAGE_CODE = 'en-us'
# Soft-coded: Application timezone for display (default UTC for safety)
# Set to 'Asia/Dubai' for UAE (UTC+4) or your office timezone
TIME_ZONE = config('DJANGO_TIME_ZONE', default='UTC')
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
# Note: STATIC_URL, STATIC_ROOT, MEDIA_URL, MEDIA_ROOT are configured
# in the S3 section below based on USE_S3 setting
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Project-root static source dir (repo-committed, deploy-time only — e.g.
# apps/pid_checker_v2's default_symbols/ picture library). Static files are
# always served locally (WhiteNoise), never from S3, regardless of USE_S3 —
# see the S3 section below, which only redirects MEDIA to S3.
STATICFILES_DIRS = [BASE_DIR / 'static']

# Default primary key field type
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# Custom User Model
AUTH_USER_MODEL = 'users.User'

# Authentication Backends
# Use custom backend for case-insensitive email authentication
AUTHENTICATION_BACKENDS = [
    'apps.users.auth_backend.CaseInsensitiveEmailBackend',  # Custom case-insensitive email auth
    'django.contrib.auth.backends.ModelBackend',  # Default Django auth (fallback)
]

# REST Framework Configuration
REST_FRAMEWORK = {
    'DEFAULT_AUTHENTICATION_CLASSES': [
        # SimpleJWT + Team & Enterprise session idle timeout (no-op unless the org policy sets one)
        'apps.enterprise.enforcement.PolicyJWTAuthentication',
    ],
    'DEFAULT_PERMISSION_CLASSES': [
        'rest_framework.permissions.IsAuthenticated',
    ],
    'DEFAULT_PARSER_CLASSES': [
        'rest_framework.parsers.JSONParser',
        'rest_framework.parsers.MultiPartParser',
        'rest_framework.parsers.FormParser',
    ],
    'DEFAULT_PAGINATION_CLASS': 'rest_framework.pagination.PageNumberPagination',
    'PAGE_SIZE': 500,  # Increased from 10 to show more items per page
    'DEFAULT_SCHEMA_CLASS': 'drf_spectacular.openapi.AutoSchema',
    'EXCEPTION_HANDLER': 'rest_framework.views.exception_handler',
    'DEFAULT_THROTTLE_RATES': {
        'planning_exports': '60/hour',
        'planning_integrations': '120/hour',
        'planning_enterprise': '240/hour',
        'sales_email_intake': '120/minute',
    },
}

# ==============================================================================
# JWT CONFIGURATION (Simple JWT)
# ==============================================================================
from datetime import timedelta

SIMPLE_JWT = {
    # Token Lifetimes
    'ACCESS_TOKEN_LIFETIME': timedelta(hours=24),  # Access token valid for 24 hours
    'REFRESH_TOKEN_LIFETIME': timedelta(days=7),   # Refresh token valid for 7 days
    'ROTATE_REFRESH_TOKENS': True,                  # Rotate refresh token on use
    'BLACKLIST_AFTER_ROTATION': False,              # Keep old refresh tokens valid
    
    # Token Types
    'AUTH_HEADER_TYPES': ('Bearer',),
    'AUTH_HEADER_NAME': 'HTTP_AUTHORIZATION',
    'USER_ID_FIELD': 'id',
    'USER_ID_CLAIM': 'user_id',
    
    # Token Classes
    'AUTH_TOKEN_CLASSES': ('rest_framework_simplejwt.tokens.AccessToken',),
    'TOKEN_TYPE_CLAIM': 'token_type',
    
    # Signing
    'ALGORITHM': 'HS256',
    'SIGNING_KEY': SECRET_KEY,
    'VERIFYING_KEY': None,
    
    # Blacklisting (optional - can be enabled later)
    'JTI_CLAIM': 'jti',
    
    # Sliding tokens (disabled)
    'SLIDING_TOKEN_REFRESH_EXP_CLAIM': 'refresh_exp',
    'SLIDING_TOKEN_LIFETIME': timedelta(hours=5),
    'SLIDING_TOKEN_REFRESH_LIFETIME': timedelta(days=1),
}

# print(f"[JWT] ====== Configuration Loaded ======")
# print(f"[JWT] Access Token Lifetime: {SIMPLE_JWT['ACCESS_TOKEN_LIFETIME']}")
# print(f"[JWT] Refresh Token Lifetime: {SIMPLE_JWT['REFRESH_TOKEN_LIFETIME']}")
# print(f"[JWT] Rotate Refresh Tokens: {SIMPLE_JWT['ROTATE_REFRESH_TOKENS']}")
# print(f"[JWT] ===================================")

# ==============================================================================
# End of JWT Configuration
# ==============================================================================

# ==============================================================================
# CORS CONFIGURATION - RAILWAY PRODUCTION READY (SOFT-CODED)
# ==============================================================================
# This configuration now uses centralized environment configuration
# from config/environments.json for proper alignment across all services

# SOFT-CODED: Sanitize any URL coming from env vars before it enters CORS_ALLOWED_ORIGINS.
# Fixes two common Railway misconfiguration patterns:
#   1. Missing scheme  → aiflowbackend.up.railway.app  becomes  https://aiflowbackend.up.railway.app
#   2. Trailing slash  → https://example.com/           becomes  https://example.com
# Returns None (skipped) for empty strings.
def sanitize_cors_origin(url: str) -> str | None:
    if not url or not url.strip():
        return None
    url = url.strip().rstrip('/')
    if url and '://' not in url:
        url = 'https://' + url
    return url or None

# PRODUCTION URLS (sanitized so Railway env values can't break CORS validation)
PRODUCTION_FRONTEND = sanitize_cors_origin(
    config('FRONTEND_URL', default='https://airflow-frontend.vercel.app')
) or 'https://airflow-frontend.vercel.app'
PRODUCTION_BACKEND = sanitize_cors_origin(
    config('BACKEND_URL', default='https://aiflowbackend-production.up.railway.app')
) or 'https://aiflowbackend-production.up.railway.app'
FRONTEND_URL = sanitize_cors_origin(
    config('FRONTEND_URL', default='http://localhost:5173')
) or 'http://localhost:5173'  # For email links
RECRUITMENT_FRONTEND_URL = config('RECRUITMENT_FRONTEND_URL', default=FRONTEND_URL).strip()
RECRUITMENT_INVITATION_DAYS = 3
RECRUITMENT_PUBLIC_LINK_DAYS = 3
RECRUITMENT_CV_AI_MODEL = config('RECRUITMENT_CV_AI_MODEL', default='gpt-4o-mini')
RECRUITMENT_CAREERS_SYNC_ENABLED = config('RECRUITMENT_CAREERS_SYNC_ENABLED', default=True, cast=bool)
RECRUITMENT_CAREERS_SYNC_INTERVAL_SECONDS = max(300, config('RECRUITMENT_CAREERS_SYNC_INTERVAL_SECONDS', default=3600, cast=int))

# Power Automate HTTP trigger used to deliver approval assignments privately in
# Microsoft Teams. Leave blank to keep Teams delivery disabled.
TEAMS_APPROVAL_WEBHOOK_URL = config('TEAMS_APPROVAL_WEBHOOK_URL', default='').strip()
TEAMS_APPROVAL_WEBHOOK_TIMEOUT = config(
    'TEAMS_APPROVAL_WEBHOOK_TIMEOUT',
    default=10,
    cast=int,
)

# Native Microsoft Graph HR integration. The client secret is read directly by
# the Graph service from MICROSOFT_GRAPH_CLIENT_SECRET and is never persisted.
MICROSOFT_GRAPH_BASE_URL = config('MICROSOFT_GRAPH_BASE_URL', default='https://graph.microsoft.com/v1.0')
SALES_MICROSOFT_GRAPH_BASE_URL = config(
    'SALES_MICROSOFT_GRAPH_BASE_URL',
    default='https://graph.microsoft.com/v1.0',
)
SALES_MICROSOFT_GRAPH_TIMEOUT = config(
    'SALES_MICROSOFT_GRAPH_TIMEOUT',
    default=30,
    cast=int,
)
# One centrally governed Entra application powers delegated Outlook sign-in for
# every RADAI employee. These values are runtime configuration, not user input.
SALES_MICROSOFT_TENANT_ID = config(
    'RADAI_SALES_GRAPH_TENANT_ID',
    default='',
).strip()
SALES_MICROSOFT_CLIENT_ID = config(
    'RADAI_SALES_GRAPH_CLIENT_ID',
    default='',
).strip()
SALES_GRAPH_TOKEN_ENCRYPTION_KEY = config(
    'SALES_GRAPH_TOKEN_ENCRYPTION_KEY',
    default=None,
)
SALES_MICROSOFT_OAUTH_REDIRECT_URI = config(
    'SALES_MICROSOFT_OAUTH_REDIRECT_URI',
    default=f'{PRODUCTION_BACKEND}/api/v1/sales/mailbox-connections/oauth/callback/',
)
SALES_EMAIL_INTAKE_WEBHOOK_KEY = config(
    'SALES_EMAIL_INTAKE_WEBHOOK_KEY',
    default='',
)
# Automatic readers require both deployment opt-in and a separately authorized
# application mailbox. No scheduled source import is enabled by a migration.
SALES_MAILBOX_SYNC_ENABLED = config('SALES_MAILBOX_SYNC_ENABLED', default=False, cast=bool)
# Local synthetic archive pilot only; no production machine file-writer grant.
SALES_TEST_ARCHIVE_FILES_ENABLED = config('SALES_TEST_ARCHIVE_FILES_ENABLED', default=False, cast=bool)

# Temporary, user-authorized bid decisions by Opportunity module readers when
# no business route exists. A configured route always takes precedence.
SALES_BID_DECISION_RBAC_FALLBACK_ENABLED = config(
    'SALES_BID_DECISION_RBAC_FALLBACK_ENABLED', default=True, cast=bool,
)

# Separate Sales document-writer authority; never borrow Finance/mailbox credentials.
# Destination must be an existing Opportunities container, explicitly verified
# by its stable drive/item IDs and complete decoded SharePoint web path.
SALES_WORKSPACE_ENABLED = config('SALES_WORKSPACE_ENABLED', default=False, cast=bool)
SALES_WORKSPACE_TENANT_ID = config('SALES_WORKSPACE_TENANT_ID', default='')
SALES_WORKSPACE_CLIENT_ID = config('SALES_WORKSPACE_CLIENT_ID', default='')
SALES_WORKSPACE_CLIENT_SECRET = config('SALES_WORKSPACE_CLIENT_SECRET', default='')
SALES_WORKSPACE_HOSTNAME = config('SALES_WORKSPACE_HOSTNAME', default='')
SALES_WORKSPACE_DRIVE_ID = config('SALES_WORKSPACE_DRIVE_ID', default='')
SALES_WORKSPACE_ROOT_ITEM_ID = config('SALES_WORKSPACE_ROOT_ITEM_ID', default='')
SALES_WORKSPACE_ROOT_PATH = config('SALES_WORKSPACE_ROOT_PATH', default='')
# Zero removes the Sales application cap; ingress, time and storage limits remain.
SALES_WORKSPACE_MAX_UPLOAD_BYTES = config('SALES_WORKSPACE_MAX_UPLOAD_BYTES', default=0, cast=int)
SALES_WORKSPACE_MAX_DOWNLOAD_BYTES = config('SALES_WORKSPACE_MAX_DOWNLOAD_BYTES', default=0, cast=int)
# Technical proposal builder (DEC-TP-001): 'legacy' keeps the 16-section composer;
# 'standard' builds the company-standard binder with backend/proposal_engine.
# Default 'standard' (user decision, 9 December 2026: Production matches local). An environment
# can still set SALES_PROPOSAL_ENGINE=legacy to keep the previous builder.
SALES_PROPOSAL_ENGINE = config('SALES_PROPOSAL_ENGINE', default='standard')
SALES_PROPOSAL_STANDARD_CONFIG = config('SALES_PROPOSAL_STANDARD_CONFIG', default='')  # '' = bundled standard
SALES_PROPOSAL_CONVERTER = config('SALES_PROPOSAL_CONVERTER', default='auto')  # auto | office | libreoffice
# Per-file limit inside imported ZIPs; 0 keeps the built-in 32 MiB default.
SALES_ZIP_MAX_ENTRY_BYTES = config('SALES_ZIP_MAX_ENTRY_BYTES', default=0, cast=int)
# Total extracted size of one ZIP import; 0 keeps the built-in 512 MiB default.
SALES_ZIP_MAX_TOTAL_BYTES = config('SALES_ZIP_MAX_TOTAL_BYTES', default=0, cast=int)
SALES_ATTACHMENT_ROOT = config('SALES_ATTACHMENT_ROOT', default='')
SALES_MAILBOX_SYNC_INTERVAL_SECONDS = config('SALES_MAILBOX_SYNC_INTERVAL_SECONDS', default=60, cast=int)
SALES_MAILBOX_SYNC_MAX_STEPS = config('SALES_MAILBOX_SYNC_MAX_STEPS', default=30, cast=int)
SALES_MAILBOX_SYNC_WORK_SECONDS = config('SALES_MAILBOX_SYNC_WORK_SECONDS', default=60, cast=int)
MICROSOFT_GRAPH_TIMEOUT = config('MICROSOFT_GRAPH_TIMEOUT', default=30, cast=int)
HR_ASSISTANT_MODEL = config('HR_ASSISTANT_MODEL', default='gpt-4o-mini')
HR_ASSISTANT_LLM_ENABLED = config('HR_ASSISTANT_LLM_ENABLED', default=False, cast=bool)

# Temporarily disabled; both inventory and destructive maintenance endpoints
# require an explicit opt-in before database cleaning can be enabled again.
DATABASE_MAINTENANCE_ENABLED = config('DATABASE_MAINTENANCE_ENABLED', default=False, cast=bool)
# SLD Checker — engineering checks on top of the electrical_comparison SLD analysis.
# When False the app's URLs return 404 (not mounted in config/urls.py).
SLD_CHECKER_ENABLED = config('SLD_CHECKER_ENABLED', default=True, cast=bool)

# ==============================================================================
# RAILWAY PRODUCTION SAFETY CHECK
# ==============================================================================
# CRITICAL: Detect if we're on Railway production and ensure core domains are set
IS_RAILWAY = config('RAILWAY_ENVIRONMENT', default='') != ''
RAILWAY_ENV_NAME = config('RAILWAY_ENVIRONMENT', default='local')

if IS_RAILWAY:
    logger.debug(f"\n[RAILWAY] 🚂 Detected Railway environment: {RAILWAY_ENV_NAME}")
    logger.debug(f"[RAILWAY] Frontend URL: {PRODUCTION_FRONTEND}")
    logger.debug(f"[RAILWAY] Backend URL: {PRODUCTION_BACKEND}")
    
    # Ensure production URLs are set correctly for Railway
    if 'radai.ae' not in PRODUCTION_FRONTEND:
        logger.debug("[RAILWAY] ⚠️  WARNING: FRONTEND_URL does not contain radai.ae")
        logger.debug("[RAILWAY] ⚠️  Using fallback: https://www.radai.ae")
        PRODUCTION_FRONTEND = 'https://www.radai.ae'
    
    if 'railway.app' not in PRODUCTION_BACKEND:
        logger.debug("[RAILWAY] ⚠️  WARNING: BACKEND_URL does not contain railway.app")
        logger.debug("[RAILWAY] ⚠️  Using fallback: https://aiflowbackend-production.up.railway.app")
        PRODUCTION_BACKEND = 'https://aiflowbackend-production.up.railway.app'
    
    logger.debug(f"[RAILWAY] ✅ Production URLs validated\n")

# ==============================================================================
# CORS CONFIGURATION (SOFT-CODED with Railway Safety)
# Setting this to True will break JWT authentication with credentials
# Railway Env Var: CORS_ALLOW_ALL_ORIGINS=False (or omit to use default)
CORS_ALLOW_ALL_ORIGINS = safe_cast_bool(config('CORS_ALLOW_ALL_ORIGINS', default='False'), False)

if CORS_ALLOW_ALL_ORIGINS:
    # If allowing all origins, disable credentials for security
    CORS_ALLOW_CREDENTIALS = False
    CORS_ALLOWED_ORIGINS = []  # Not used when allow all is True
    logger.debug("[CORS] WARNING  WARNING: CORS_ALLOW_ALL_ORIGINS is True - ALL origins allowed!")
else:
    # SOFT-CODED: Use centralized configuration if available
    if CENTRALIZED_CONFIG_AVAILABLE:
        logger.debug("[CORS] ✅ Using centralized environment configuration")
        CORS_ALLOWED_ORIGINS = get_cors_origins()
        logger.debug(f"[CORS] Current environment: {get_environment()}")
    else:
        # Fallback to environment variable or defaults
        CORS_ORIGINS_ENV = config('CORS_ALLOWED_ORIGINS', default='')
        if CORS_ORIGINS_ENV:
            # If env var is set, use it (comma-separated list) — sanitize each entry
            CORS_ALLOWED_ORIGINS = [
                sanitized for origin in CORS_ORIGINS_ENV.split(',')
                if (sanitized := sanitize_cors_origin(origin))
            ]
        else:
            # Use default list
            CORS_ALLOWED_ORIGINS = [
                # Production - Custom Domain
                'https://radai.ae',
                'https://www.radai.ae',
                'http://radai.ae',  # Include HTTP for redirects
                'http://www.radai.ae',
                # Production - Vercel
                PRODUCTION_FRONTEND,
                PRODUCTION_BACKEND,
                # Development
                'http://localhost:3000',
                'http://localhost:5173',
                'http://localhost:5175',
                'http://127.0.0.1:3000',
                'http://127.0.0.1:5173',
                'http://127.0.0.1:5175',
            ]
    
    # CRITICAL: Always add production domains regardless of config source
    # This ensures Railway production always accepts requests from www.radai.ae
    production_domains = [
        'https://radai.ae',
        'https://www.radai.ae',
        'http://radai.ae',
        'http://www.radai.ae',
        'https://aiflowbackend-production.up.railway.app',
    ]
    for domain in production_domains:
        if domain not in CORS_ALLOWED_ORIGINS:
            CORS_ALLOWED_ORIGINS.append(domain)
    
    # Always add backend URL to allowed origins (for Railway health checks)
    BACKEND_URL_CORS = sanitize_cors_origin(config('BACKEND_URL', default=''))
    if BACKEND_URL_CORS and BACKEND_URL_CORS not in CORS_ALLOWED_ORIGINS:
        CORS_ALLOWED_ORIGINS.append(BACKEND_URL_CORS)
    
    # Always add frontend URL to allowed origins
    FRONTEND_URL_CORS = sanitize_cors_origin(config('FRONTEND_URL', default=''))
    if FRONTEND_URL_CORS and FRONTEND_URL_CORS not in CORS_ALLOWED_ORIGINS:
        CORS_ALLOWED_ORIGINS.append(FRONTEND_URL_CORS)
    
    # Allow credentials (REQUIRED for JWT tokens in Authorization header)
    CORS_ALLOW_CREDENTIALS = True

# Allow all standard methods
CORS_ALLOW_METHODS = ['GET', 'POST', 'PUT', 'PATCH', 'DELETE', 'OPTIONS']

# Allow all necessary headers
CORS_ALLOW_HEADERS = [
    'accept',
    'accept-encoding',
    'authorization',
    'content-type',
    'dnt',
    'origin',
    'user-agent',
    'x-csrftoken',
    'x-requested-with',
    'cache-control',
    'pragma',
    'x-radai-background',  # marks background polling so it doesn't count as user activity
]

# Expose headers for downloads
CORS_EXPOSE_HEADERS = [
    'content-disposition', 'content-type', 'cache-control',
    'X-Approval-Record-PR-Source', 'X-Approval-Record-PO-Source', 'X-PO-Attachment-Warnings',
]

# Cache preflight for 1 hour
CORS_PREFLIGHT_MAX_AGE = safe_cast_int(config('CORS_PREFLIGHT_MAX_AGE', default='3600'), 3600)

# Allow regex patterns for Vercel previews and localhost (only if not allowing all)
if not CORS_ALLOW_ALL_ORIGINS:
    CORS_ALLOWED_ORIGIN_REGEXES = [
        r'^https://.*\.vercel\.app$',
        r'^http://localhost:\d+$',
        r'^http://127\.0\.0\.1:\d+$',
    ]
else:
    CORS_ALLOWED_ORIGIN_REGEXES = []

# Additional CORS settings for preflight
CORS_ALLOW_PRIVATE_NETWORK = True

logger.debug("\n" + "="*70)
logger.debug("[CORS] ====== CORS CONFIGURATION ======")
if IS_RAILWAY:
    logger.debug(f"[CORS] 🚂 Railway Environment: {RAILWAY_ENV_NAME}")
logger.debug("="*70)
logger.debug(f"[CORS] Allow All Origins: {CORS_ALLOW_ALL_ORIGINS}")
if not CORS_ALLOW_ALL_ORIGINS:
    logger.debug(f"[CORS] Allowed Origins Count: {len(CORS_ALLOWED_ORIGINS)}")
    logger.debug(f"[CORS] Allowed Origins:")
    for origin in CORS_ALLOWED_ORIGINS:
        # Highlight production domains
        if 'radai.ae' in origin or 'railway.app' in origin:
            logger.debug(f"  ✅ {origin}  <-- PRODUCTION")
        else:
            logger.debug(f"  - {origin}")
logger.debug(f"[CORS] Allow Credentials: {CORS_ALLOW_CREDENTIALS}")
logger.debug(f"[CORS] Preflight Max Age: {CORS_PREFLIGHT_MAX_AGE}s")
logger.debug(f"[CORS] Frontend URL: {PRODUCTION_FRONTEND}")
logger.debug(f"[CORS] Backend URL: {PRODUCTION_BACKEND}")
if IS_RAILWAY:
    logger.debug(f"[CORS] Railway Health Check: {PRODUCTION_BACKEND}/api/v1/health/")
logger.debug("="*70 + "\n")

# ==============================================================================
# CSRF CONFIGURATION (SOFT-CODED)
# ==============================================================================

# SOFT-CODED: Use centralized configuration if available
if CENTRALIZED_CONFIG_AVAILABLE:
    logger.debug("[CSRF] ✅ Using centralized environment configuration")
    CSRF_TRUSTED_ORIGINS = get_csrf_origins()
else:
    # Fallback: Build CSRF trusted origins from CORS origins
    CSRF_TRUSTED_ORIGINS = [
        'https://radai.ae',
        'https://www.radai.ae',
        PRODUCTION_FRONTEND,
        PRODUCTION_BACKEND,
        'http://localhost:3000',
        'http://localhost:5173',
    ]

    # Add any additional origins from environment
    if not CORS_ALLOW_ALL_ORIGINS and CORS_ALLOWED_ORIGINS:
        for origin in CORS_ALLOWED_ORIGINS:
            if origin not in CSRF_TRUSTED_ORIGINS and origin.startswith('https'):
                CSRF_TRUSTED_ORIGINS.append(origin)

# CRITICAL: Always add production domains to CSRF regardless of config source
production_csrf_domains = [
    'https://radai.ae',
    'https://www.radai.ae',
    'https://aiflowbackend-production.up.railway.app',
]
for domain in production_csrf_domains:
    if domain not in CSRF_TRUSTED_ORIGINS:
        CSRF_TRUSTED_ORIGINS.append(domain)

# CSRF settings - Important for API endpoints
CSRF_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SAMESITE = 'None' if not DEBUG else 'Lax'
CSRF_USE_SESSIONS = False
CSRF_COOKIE_HTTPONLY = False  # Allow JavaScript to read for API calls

logger.debug(f"[CSRF] Trusted Origins: {len(CSRF_TRUSTED_ORIGINS)} domains")
for origin in CSRF_TRUSTED_ORIGINS:
    logger.debug(f"  - {origin}")

# ==============================================================================
# End of CORS/CSRF Configuration
# ==============================================================================

# ==============================================================================
# CACHE CONFIGURATION (Redis)
# ==============================================================================
# Cache backend for session storage, task progress tracking, and performance optimization
# Railway: Set REDIS_URL environment variable (e.g., redis://default:password@host:port)
# Docker: Uses redis:6379 by default
# Fallback: Uses in-memory cache if Redis not available (Railway without Redis plugin)

REDIS_URL = config('REDIS_URL', default=None)
REDIS_HOST = config('REDIS_HOST', default=None)

if REDIS_URL:
    # Railway or external Redis (URL-based configuration)
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': REDIS_URL,
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                # Cache-backed controls must fail open if Redis is briefly unavailable;
                # core API requests and export auditing remain authoritative in SQL.
                'IGNORE_EXCEPTIONS': True,
                'SOCKET_CONNECT_TIMEOUT': 5,  # seconds
                'SOCKET_TIMEOUT': 5,  # seconds
                'RETRY_ON_TIMEOUT': True,
                'MAX_CONNECTIONS': 50,
                'CONNECTION_POOL_KWARGS': {
                    'max_connections': 50,
                    'retry_on_timeout': True,
                },
            },
            'KEY_PREFIX': 'radai',
            'TIMEOUT': 300,  # 5 minutes default
        }
    }
    logger.debug(f"[CACHE] OK Redis cache configured (URL-based)")
    logger.debug(f"[CACHE] URL: {REDIS_URL.split('@')[0]}@***")  # Hide credentials
elif REDIS_HOST and REDIS_HOST != 'None':
    # Docker Compose: host/port configuration
    REDIS_PORT = config('REDIS_PORT', default=6379, cast=int)
    REDIS_PASSWORD = config('REDIS_PASSWORD', default=None)
    
    redis_location = f"redis://{':' + REDIS_PASSWORD + '@' if REDIS_PASSWORD else ''}{REDIS_HOST}:{REDIS_PORT}/1"
    
    CACHES = {
        'default': {
            'BACKEND': 'django_redis.cache.RedisCache',
            'LOCATION': redis_location,
            'OPTIONS': {
                'CLIENT_CLASS': 'django_redis.client.DefaultClient',
                'IGNORE_EXCEPTIONS': True,
                'SOCKET_CONNECT_TIMEOUT': 5,
                'SOCKET_TIMEOUT': 5,
                'RETRY_ON_TIMEOUT': True,
                'MAX_CONNECTIONS': 50,
            },
            'KEY_PREFIX': 'radai',
            'TIMEOUT': 300,
        }
    }
    logger.debug(f"[CACHE] OK Redis cache configured (host-based)")
    logger.debug(f"[CACHE] Host: {REDIS_HOST}:{REDIS_PORT}")
else:
    # Fallback: In-memory cache (Railway without Redis plugin)
    CACHES = {
        'default': {
            'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
            'LOCATION': 'radai-cache',
            'TIMEOUT': 300,
            'OPTIONS': {
                'MAX_ENTRIES': 1000,
            }
        }
    }
    logger.debug(f"[CACHE] WARNING Using in-memory cache (Redis not configured)")
    logger.debug(f"[CACHE] Note: Cache will be lost on restart. Set REDIS_URL for persistent cache.")

# ==============================================================================
# End of Cache Configuration
# ==============================================================================

# ==============================================================================
# CELERY CONFIGURATION (Task Queue)
# ==============================================================================
# Celery broker and result backend - uses same Redis configuration as cache
# Railway: Set REDIS_URL or CELERY_BROKER_URL environment variable
# Docker: Uses redis:6379 by default
# Fallback: Celery disabled if Redis not available

if REDIS_URL:
    # Use the same Redis URL for Celery (different database number for separation)
    CELERY_BROKER_URL = config('CELERY_BROKER_URL', default=REDIS_URL.replace('/1', '/0'))
    CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default=REDIS_URL.replace('/1', '/0'))
    logger.debug(f"[CELERY] OK Broker configured (URL-based)")
elif REDIS_HOST and REDIS_HOST != 'None':
    # Fallback to host/port configuration
    REDIS_PORT = config('REDIS_PORT', default=6379, cast=int)
    CELERY_BROKER_URL = config('CELERY_BROKER_URL', default=f'redis://{REDIS_HOST}:{REDIS_PORT}/0')
    CELERY_RESULT_BACKEND = config('CELERY_RESULT_BACKEND', default=f'redis://{REDIS_HOST}:{REDIS_PORT}/0')
    logger.debug(f"[CELERY] OK Broker configured (host-based): {REDIS_HOST}:{REDIS_PORT}")
else:
    # No Redis available - disable Celery (tasks will run synchronously)
    CELERY_TASK_ALWAYS_EAGER = True
    CELERY_TASK_EAGER_PROPAGATES = True
    CELERY_BROKER_URL = None
    CELERY_RESULT_BACKEND = None  # No backend needed for EAGER mode
    logger.debug(f"[CELERY] WARNING Running in EAGER mode (Redis not configured)")
    logger.debug(f"[CELERY] Note: Tasks run synchronously. Set REDIS_URL for async tasks.")

# Check if EAGER mode is explicitly requested via environment variable.
# IMPORTANT: preserve True set by the no-Redis branch above; only override if explicitly
# provided in the environment so we never clobber the safe synchronous fallback.
_eager_already_set = globals().get('CELERY_TASK_ALWAYS_EAGER', False)
CELERY_TASK_ALWAYS_EAGER = config(
    'CELERY_TASK_ALWAYS_EAGER',
    default=_eager_already_set,
    cast=bool,
)
CELERY_TASK_EAGER_PROPAGATES = config(
    'CELERY_TASK_EAGER_PROPAGATES',
    default=CELERY_TASK_ALWAYS_EAGER,
    cast=bool,
)

if CELERY_TASK_ALWAYS_EAGER:
    logger.debug(f"[CELERY] ⚡ EAGER mode enabled via environment variable")
    logger.debug(f"[CELERY] ⚡ Tasks will execute synchronously (immediate results)")

# SOFT-CODED: opt-in flag for the base_extraction endpoint to prefer Celery
# over thread-based extraction.  False by default (safe for all environments).
# Set CELERY_BASE_EXTRACTION_PREFER_CELERY=true in Railway env vars only when
# a live Redis broker is confirmed to be available.
CELERY_BASE_EXTRACTION_PREFER_CELERY = config(
    'CELERY_BASE_EXTRACTION_PREFER_CELERY', default=False, cast=bool
)
logger.debug(f"[CELERY] base_extraction prefer_celery: {CELERY_BASE_EXTRACTION_PREFER_CELERY}")

# Planning jobs normally run through Celery. If the broker cannot accept a task,
# keep the user request non-blocking by handing the durable job to one bounded
# local recovery thread. Disable only when the deployment guarantees a live
# external worker and should fail closed instead.
PLANNING_JOB_LOCAL_FALLBACK = config(
    'PLANNING_JOB_LOCAL_FALLBACK', default=True, cast=bool,
)
logger.debug(f"[CELERY] planning local fallback: {PLANNING_JOB_LOCAL_FALLBACK}")

CELERY_ACCEPT_CONTENT = ['application/json']
CELERY_TASK_SERIALIZER = 'json'
CELERY_RESULT_SERIALIZER = 'json'
CELERY_TIMEZONE = TIME_ZONE

# SOFT-CODED: Worker-crash resilience. When a Celery worker is killed mid-task
# (Railway OOM SIGTERM, container restart, deploy), the task message is
# returned to the broker and re-executed once the worker is back, instead of
# surfacing "WorkerLostError: Worker exited prematurely (SIGTERM)" to the user.
#   CELERY_TASK_ACKS_LATE             → ack the message only after the task
#                                       finishes (default: True)
#   CELERY_TASK_REJECT_ON_WORKER_LOST → requeue the task when its worker dies
#                                       (default: True)
CELERY_TASK_ACKS_LATE = config('CELERY_TASK_ACKS_LATE', default=True, cast=bool)
CELERY_TASK_REJECT_ON_WORKER_LOST = config('CELERY_TASK_REJECT_ON_WORKER_LOST', default=True, cast=bool)
logger.debug(f"[CELERY] acks_late={CELERY_TASK_ACKS_LATE} reject_on_worker_lost={CELERY_TASK_REJECT_ON_WORKER_LOST}")

# SOFT-CODED: Broker transport options — ensures .delay() fails fast when
# the Redis broker is unreachable (slow timeout vs immediate ERRNO 111).
# Values come from environment variables with safe defaults.
# CELERY_BROKER_CONNECTION_TIMEOUT: how long (seconds) to wait for broker TCP connect
CELERY_BROKER_CONNECTION_TIMEOUT = config('CELERY_BROKER_CONNECTION_TIMEOUT', default=5, cast=float)
CELERY_BROKER_TRANSPORT_OPTIONS = {
    # Redis socket timeouts — fail fast if broker is unreachable
    'socket_connect_timeout': CELERY_BROKER_CONNECTION_TIMEOUT,
    'socket_timeout':         CELERY_BROKER_CONNECTION_TIMEOUT * 2,  # read/write ops
    # Retry once only so .delay() raises quickly instead of blocking
    'max_retries':     1,
    'interval_start':  0,
    'interval_step':   0.2,
    'interval_max':    0.5,
    # Long visibility timeout so heavy OCR tasks are not re-queued mid-flight
    'visibility_timeout': 43200,  # 12 hours
}
logger.debug(f"[CELERY] Broker connect timeout: {CELERY_BROKER_CONNECTION_TIMEOUT}s")

# AI Model hub — SSRF guard: plain http is allowed only for these on-prem hosts
AI_HUB_HTTP_ALLOW_HOSTS = [
    h.strip() for h in config('AI_HUB_HTTP_ALLOW_HOSTS',
                              default='localhost,127.0.0.1,host.docker.internal').split(',')
    if h.strip()
]
# Optional server-side env credentials: {"openai": "sk-...", "ollama": {"base_url": "http://..."}}
AI_HUB_SERVER_KEYS = config('AI_HUB_SERVER_KEYS', default='{}', cast=lambda v: __import__('json').loads(v))

# Never print broker URLs: Railway Redis URLs contain credentials.
if CELERY_BROKER_URL:
    logger.debug("[CELERY] Broker: configured")
else:
    logger.debug("[CELERY] Broker: None (EAGER mode)")
if CELERY_RESULT_BACKEND:
    logger.debug("[CELERY] Result Backend: configured")
else:
    logger.debug("[CELERY] Result Backend: None")

# Celery Beat — scheduled tasks
# Run daily at 02:00 server time; the task self-skips unless PayrollSchedule.enabled
# and the calendar day matches the configured day_of_month / days_after_month_end.
from celery.schedules import crontab  # noqa: E402
CELERY_BEAT_SCHEDULE = {
    'ai-workforce-daily-snapshot': {
        'task': 'rbac.capture_ai_workforce',
        'schedule': crontab(hour=0, minute=5),
    },
    'enquiry-sla-escalation-every-15-minutes': {
        'task': 'core.process_enquiry_sla_escalations',
        'schedule': crontab(minute='*/15'),
    },
    'auto-generate-monthly-payroll': {
        # Must match the @shared_task(name=...) registered name, not the
        # dotted module path — Celery Beat dispatches by registry name.
        # Both apps/finance/tasks.py and apps/finance/payroll_automation.py
        # register a task under this same name; only tasks.py is picked up
        # by app.autodiscover_tasks() (payroll_automation.py is only ever
        # imported by the generate_payroll_automated management command),
        # so this dispatches to apps/finance/tasks.py's implementation.
        'task': 'finance.auto_generate_monthly_payroll',
        'schedule': crontab(hour=2, minute=0),
    },
    'ai-hub-catalogue-sync': {
        'task': 'core.sync_ai_catalogue',
        'schedule': crontab(hour=2, minute=0),
    },
    'hr-joining-watch-daily': {
        'task': 'hr_core.joining_watch_reminder',
        'schedule': crontab(hour=4, minute=0),  # 08:00 in the UAE (schedules run in UTC)
        'options': {'expires': 6 * 60 * 60},
    },
    'hr-process-overdue-workflows': {
        'task': 'hr_core.process_overdue_workflows',
        'schedule': crontab(minute='*/15'),
        'options': {'expires': 15 * 60},
    },
}

# ─────────────────────────────────────────────────────────────────────────────
# Merge each app's own BEAT_SCHEDULE dict (soft-coded — adding a periodic
# task to a new app is one line there, no edits needed here or in
# config/celery.py). Done here, at settings.py module level, rather than in
# celery.py: this module always finishes executing before django.setup()
# populates the app registry, and none of these config.py files import
# models — they only build crontab() schedules — so it's safe this early.
# ─────────────────────────────────────────────────────────────────────────────
# Portfolio credentials stay server-side. A sharing link can be resolved once;
# the scheduled reader uses stable drive/item identifiers.
PORTFOLIO_SYNC_ENABLED = config('PORTFOLIO_SYNC_ENABLED', default=False, cast=bool)
PORTFOLIO_SYNC_INTERVAL_SECONDS = config('PORTFOLIO_SYNC_INTERVAL_SECONDS', default=3600, cast=int)
PORTFOLIO_REPORT_STALE_DAYS = config('PORTFOLIO_REPORT_STALE_DAYS', default=7, cast=int)
PORTFOLIO_SHAREPOINT_TENANT_ID = config('PORTFOLIO_SHAREPOINT_TENANT_ID', default='')
PORTFOLIO_SHAREPOINT_CLIENT_ID = config('PORTFOLIO_SHAREPOINT_CLIENT_ID', default='')
PORTFOLIO_SHAREPOINT_CLIENT_SECRET = config('PORTFOLIO_SHAREPOINT_CLIENT_SECRET', default='')
PORTFOLIO_SHAREPOINT_DRIVE_ID = config('PORTFOLIO_SHAREPOINT_DRIVE_ID', default='')
PORTFOLIO_SHAREPOINT_ITEM_ID = config('PORTFOLIO_SHAREPOINT_ITEM_ID', default='')
PORTFOLIO_SHAREPOINT_URL = config('PORTFOLIO_SHAREPOINT_URL', default='')

# Finance reads its own invoice workbook into the existing receivables source.
# Credentials and identifiers are intentionally independent of the POC workbook.
FINANCE_SHAREPOINT_SYNC_ENABLED = config('FINANCE_SHAREPOINT_SYNC_ENABLED', default=False, cast=bool)
FINANCE_SHAREPOINT_SYNC_INTERVAL_SECONDS = config('FINANCE_SHAREPOINT_SYNC_INTERVAL_SECONDS', default=3600, cast=int)
FINANCE_SHAREPOINT_TENANT_ID = config('FINANCE_SHAREPOINT_TENANT_ID', default='')
FINANCE_SHAREPOINT_CLIENT_ID = config('FINANCE_SHAREPOINT_CLIENT_ID', default='')
FINANCE_SHAREPOINT_CLIENT_SECRET = config('FINANCE_SHAREPOINT_CLIENT_SECRET', default='')
FINANCE_SHAREPOINT_DRIVE_ID = config('FINANCE_SHAREPOINT_DRIVE_ID', default='')
FINANCE_SHAREPOINT_ITEM_ID = config('FINANCE_SHAREPOINT_ITEM_ID', default='')
FINANCE_SHAREPOINT_URL = config('FINANCE_SHAREPOINT_URL', default='')

for _app_config_module in (
    'apps.timesheet.config',
    'apps.project_control.config',
    'apps.finance.config',
    'apps.dashboard.config',
    'apps.payroll.config',
    'apps.usage_tracking.config',
):
    try:
        import importlib as _importlib
        _mod = _importlib.import_module(_app_config_module)
        CELERY_BEAT_SCHEDULE.update(getattr(_mod, 'BEAT_SCHEDULE', {}))
    except Exception as _e:
        logger.debug(f'[CELERY BEAT] WARNING: failed to load schedule from {_app_config_module}: {_e}')

from apps.portfolio.schedule import portfolio_beat_schedule
CELERY_BEAT_SCHEDULE.update(portfolio_beat_schedule(
    enabled=PORTFOLIO_SYNC_ENABLED, interval_seconds=PORTFOLIO_SYNC_INTERVAL_SECONDS))

from apps.finance.sharepoint_schedule import finance_sharepoint_beat_schedule
CELERY_BEAT_SCHEDULE.update(finance_sharepoint_beat_schedule(
    enabled=FINANCE_SHAREPOINT_SYNC_ENABLED,
    interval_seconds=FINANCE_SHAREPOINT_SYNC_INTERVAL_SECONDS))

from apps.sales.schedule import mailbox_sync_beat_schedule
CELERY_BEAT_SCHEDULE.update(mailbox_sync_beat_schedule(
    enabled=SALES_MAILBOX_SYNC_ENABLED,
    interval_seconds=SALES_MAILBOX_SYNC_INTERVAL_SECONDS,
))
if SALES_WORKSPACE_ENABLED:
    CELERY_BEAT_SCHEDULE['sales-opportunity-workspaces'] = {
        'task': 'apps.sales.tasks.dispatch_opportunity_workspaces',
        'schedule': 60.0, 'options': {'expires': 60},
    }

# Private RADAI documents do not require SharePoint workspace activation.
CELERY_BEAT_SCHEDULE['sales-document-classifications'] = {
    'task': 'apps.sales.tasks.dispatch_document_classifications',
    'schedule': 60.0, 'options': {'expires': 60},
}
CELERY_BEAT_SCHEDULE['sales-opportunity-analyses'] = {
    'task': 'apps.sales.tasks.dispatch_opportunity_analyses',
    'schedule': 15.0, 'options': {'expires': 15},
}
CELERY_BEAT_SCHEDULE['sales-opportunity-zip-imports'] = {
    'task': 'apps.sales.tasks.dispatch_opportunity_zip_imports',
    'schedule': 30.0, 'options': {'expires': 30},
}
CELERY_BEAT_SCHEDULE['sales-proposal-builds'] = {
    'task': 'apps.sales.tasks.dispatch_proposal_builds',
    'schedule': 30.0, 'options': {'expires': 30},
}
CELERY_BEAT_SCHEDULE['sales-planning-setups'] = {   # DEC-TP-002 Phase 2
    'task': 'apps.sales.tasks.dispatch_planning_setups',
    'schedule': 30.0, 'options': {'expires': 30},
}

# ==============================================================================
if RECRUITMENT_CAREERS_SYNC_ENABLED:
    CELERY_BEAT_SCHEDULE['hr-careers-position-sync'] = {
        'task': 'hr_core.sync_rejlers_positions',
        'schedule': float(RECRUITMENT_CAREERS_SYNC_INTERVAL_SECONDS),
        'options': {'expires': RECRUITMENT_CAREERS_SYNC_INTERVAL_SECONDS},
    }
# End of Celery Configuration
# ==============================================================================

# Process Datasheet - Dynamic Retry Configuration
DATASHEET_MAX_RETRIES = config('DATASHEET_MAX_RETRIES', default=5, cast=int)
DATASHEET_TASK_TIMEOUT = config('DATASHEET_TASK_TIMEOUT', default=600, cast=int)  # 10 minutes
DATASHEET_RETRY_BACKOFF = config('DATASHEET_RETRY_BACKOFF', default=2, cast=int)  # Exponential backoff multiplier

# API Documentation
SPECTACULAR_SETTINGS = {
    'TITLE': 'RADAI API',
    'DESCRIPTION': 'Smart API for RADAI application',
    'VERSION': '1.0.0',
    'SERVE_INCLUDE_SCHEMA': False,
}

# ==============================================================================
# AWS S3 CONFIGURATION (SECURE)
# ==============================================================================

# Enable S3 storage (set to True to use S3, False to use local storage)
# IMPORTANT: Requires S3_READY=True to prevent deployment failures with invalid credentials
USE_S3_CONFIG = safe_cast_bool(config('USE_S3', default='False'), False)
S3_READY = safe_cast_bool(config('S3_READY', default='False'), False)

# Smart S3 validation: Require explicit S3_READY flag to prevent credential errors
if USE_S3_CONFIG and not S3_READY:
    logger.debug("WARNING  [S3] USE_S3=True but S3_READY=False. Using local storage for safety.")
    logger.debug("    Set S3_READY=True on Railway after updating AWS credentials.")
    USE_S3 = False
elif USE_S3_CONFIG and S3_READY:
    # Double-check credentials are present
    aws_access_key = config('AWS_ACCESS_KEY_ID', default='')
    aws_secret_key = config('AWS_SECRET_ACCESS_KEY', default='')
    aws_bucket_name = config('AWS_STORAGE_BUCKET_NAME', default='')
    
    # Validate that all required S3 configuration is present
    if not aws_access_key or not aws_secret_key or not aws_bucket_name:
        logger.debug("WARNING  [S3] Credentials incomplete despite S3_READY=True. Falling back to local storage.")
        logger.debug(f"    - AWS_ACCESS_KEY_ID: {'OK Set' if aws_access_key else '✗ Missing'}")
        logger.debug(f"    - AWS_SECRET_ACCESS_KEY: {'OK Set' if aws_secret_key else '✗ Missing'}")
        logger.debug(f"    - AWS_STORAGE_BUCKET_NAME: {'OK Set' if aws_bucket_name else '✗ Missing'}")
        USE_S3 = False  # Disable S3 if credentials are incomplete
    else:
        logger.debug(f"OK [S3] Enabled with bucket: {aws_bucket_name}")
        USE_S3 = True
else:
    USE_S3 = False

if USE_S3:
    # AWS Credentials - LOADED FROM ENVIRONMENT (NEVER HARDCODE)
    # Boto3 automatically checks:
    # 1. Environment variables: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
    # 2. IAM Role (EC2, ECS, Lambda) - PREFERRED for production
    # 3. AWS credentials file (~/.aws/credentials)
    
    # Expose credentials as settings for explicit boto3 usage (soft-coded)
    # These are read from environment variables, NEVER hardcoded
    AWS_ACCESS_KEY_ID = config('AWS_ACCESS_KEY_ID', default='')
    AWS_SECRET_ACCESS_KEY = config('AWS_SECRET_ACCESS_KEY', default='')
    
    # WARNING CRITICAL: S3 bucket must exist before deployment
    # Railway Env Var: AWS_STORAGE_BUCKET_NAME=user-management-rejlers (production bucket)
    # Only configure S3 if bucket name is set (prevents startup errors)
    AWS_STORAGE_BUCKET_NAME = config('AWS_STORAGE_BUCKET_NAME', default='')
    
    if AWS_STORAGE_BUCKET_NAME:
        # S3 Configuration
        AWS_S3_REGION_NAME = config('AWS_S3_REGION_NAME', default='us-east-1')
        
        # Security: Use AWS Signature Version 4 (required for some regions)
        AWS_S3_SIGNATURE_VERSION = 's3v4'
        
        # Force region-specific endpoint — presigned URLs for opt-in regions
        # (e.g. me-central-1 / UAE) break if boto3 uses the global s3.amazonaws.com
        # endpoint because S3 redirects invalidate the Signature=host header.
        AWS_S3_ENDPOINT_URL = f'https://s3.{AWS_S3_REGION_NAME}.amazonaws.com'
        
        # Security: Enable encryption at rest
        AWS_S3_ENCRYPTION = True
        
        # Security: All files are private by default
        AWS_DEFAULT_ACL = 'private'
        
        # Security: Use presigned URLs instead of public URLs
        AWS_S3_CUSTOM_DOMAIN = None
        AWS_QUERYSTRING_AUTH = True
        
        # URL expiration for presigned URLs (1 hour)
        AWS_QUERYSTRING_EXPIRE = 3600

        # Per-feature presigned URL expiry (soft-coded, env-overridable)
        IO_LIST_PDF_PRESIGN_EXPIRY = int(config('IO_LIST_PDF_PRESIGN_EXPIRY', default='3600'))
        
        # Performance: Connection settings
        AWS_S3_MAX_MEMORY_SIZE = 100 * 1024 * 1024  # 100MB
        AWS_S3_FILE_OVERWRITE = False  # Don't overwrite files
        
        # Storage backends
        DEFAULT_FILE_STORAGE = 'apps.core.storage_backends.MediaStorage'
        # Keep static files local, only use S3 for media/documents
        STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'
        
        # Media files (uploaded by users) - use S3
        MEDIA_URL = f'https://{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.amazonaws.com/media/'
        
        # Static files (CSS/JS) - use local storage
        STATIC_ROOT = BASE_DIR / 'staticfiles'
        STATIC_URL = '/static/'
    else:
        # S3 enabled but bucket not configured - use local storage
        logger.debug("WARNING  USE_S3=True but AWS_STORAGE_BUCKET_NAME not set. Using local storage.")
        MEDIA_ROOT = BASE_DIR / 'media'
        MEDIA_URL = '/media/'
        # V-05: private document prefixes get expiring signed URLs (apps.core.private_media).
        DEFAULT_FILE_STORAGE = 'apps.core.private_media.SignedFileSystemStorage'
        STATIC_ROOT = BASE_DIR / 'staticfiles'
        STATIC_URL = '/static/'
        STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'
else:
    # Local storage configuration (development/production without S3)
    MEDIA_ROOT = BASE_DIR / 'media'
    MEDIA_URL = '/media/'
    # V-05: private document prefixes get expiring signed URLs (apps.core.private_media),
    # the local counterpart of private S3 objects with presigned URLs.
    DEFAULT_FILE_STORAGE = 'apps.core.private_media.SignedFileSystemStorage'
    STATIC_ROOT = BASE_DIR / 'staticfiles'
    STATIC_URL = '/static/'
    STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

# ─────────────────────────────────────────────────────────────────────
# Large-file upload tuning (soft-coded via env vars)
# ─────────────────────────────────────────────────────────────────────
# Engineering source documents (P&IDs, spec books, scanned catalogues) can
# legitimately reach ~1 GB. The defaults below match the frontend cap
# (VITE_SPEC_MAX_FILE_MB = 1024) and the Gunicorn worker timeout.
#
# Override per env without code deploy:
#   DJANGO_DATA_UPLOAD_MAX_MEMORY_SIZE  → total non-file request body cap (bytes)
#   DJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE  → in-memory file threshold; above this
#                                         Django spools to disk via TemporaryFileUploadHandler
#   DJANGO_DATA_UPLOAD_MAX_NUMBER_FIELDS → multipart field count cap
# ─────────────────────────────────────────────────────────────────────
_GB = 1024 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = int(
    config('DJANGO_DATA_UPLOAD_MAX_MEMORY_SIZE', default=str(2 * _GB))
)  # 2 GB headroom for ~1 GB files + form fields
FILE_UPLOAD_MAX_MEMORY_SIZE = int(
    config('DJANGO_FILE_UPLOAD_MAX_MEMORY_SIZE', default=str(5 * 1024 * 1024))
)  # 5 MB — anything larger streams to a temp file on disk (no RAM blow-up)
DATA_UPLOAD_MAX_NUMBER_FIELDS = int(
    config('DJANGO_DATA_UPLOAD_MAX_NUMBER_FIELDS', default='10000')
)
FILE_UPLOAD_HANDLERS = [
    'django.core.files.uploadhandler.TemporaryFileUploadHandler',
]

# ─────────────────────────────────────────────────────────────────────
# Wrench → S3 Export — dedicated bucket (soft-coded via env var)
# Set `WRENCH_S3_BUCKET` in .env / Railway. Falls back to 'wrench-radai'.
# Used by apps.wrench_integration.s3_service._get_bucket()
# ─────────────────────────────────────────────────────────────────────
WRENCH_S3_BUCKET = config('WRENCH_S3_BUCKET', default='wrench-radai')

# ─────────────────────────────────────────────────────────────────────
# Payroll Intelligence — S3 prefix config (reuses AWS_STORAGE_BUCKET_NAME)
# Files land in payroll/slips/, payroll/documents/, payroll/exports/
# ─────────────────────────────────────────────────────────────────────
PAYROLL_S3_PREFIX          = config('PAYROLL_S3_PREFIX',         default='payroll/slips')
PAYROLL_DOCS_S3_PREFIX     = config('PAYROLL_DOCS_S3_PREFIX',    default='payroll/documents')
PAYROLL_EXPORTS_S3_PREFIX  = config('PAYROLL_EXPORTS_S3_PREFIX', default='payroll/exports')

# Mirror mode for project-document exports to S3 (soft-coded, opt-in).
#   'flat'      → wrench/projects/{order_no}/documents/{doc_no}{ext}   (default)
#   'genealogy' → wrench/projects/{order_no}/{folder1}/{folder2}/.../{doc_no}{ext}
# 'genealogy' rebuilds the original R:\Projects folder hierarchy in S3 by
# honouring each Wrench document's GENEALOGY_STRING. See
# apps.wrench_integration.s3_documents_service for details.
WRENCH_S3_MIRROR_MODE = config('WRENCH_S3_MIRROR_MODE', default='flat')

# OpenAI Configuration (existing)
OPENAI_API_KEY = config('OPENAI_API_KEY', default='')
OPENAI_MODEL = config('OPENAI_MODEL', default='gpt-4o')

# Optional server Anthropic configuration; email review selects a provider
# explicitly and never borrows credentials/model names from another provider.
ANTHROPIC_API_KEY = config('ANTHROPIC_API_KEY', default='')
ANTHROPIC_MODEL = config('ANTHROPIC_MODEL', default='')

# Sales email AI is an explicit server-side integration. Email content is sent
# only after current mailbox/intake authorization; no project BYOK key is used.
SALES_EMAIL_AI_ENABLED = config('SALES_EMAIL_AI_ENABLED', default=False, cast=bool)
SALES_EMAIL_AI_PROVIDER = config('SALES_EMAIL_AI_PROVIDER', default='openai')
SALES_EMAIL_AI_API_KEY = config('SALES_EMAIL_AI_API_KEY', default='')
SALES_EMAIL_AI_MODEL = config('SALES_EMAIL_AI_MODEL', default='')
SALES_EMAIL_AI_TIMEOUT_SECONDS = config('SALES_EMAIL_AI_TIMEOUT_SECONDS', default=12, cast=float)
SALES_EMAIL_AI_MAX_OUTPUT_TOKENS = config('SALES_EMAIL_AI_MAX_OUTPUT_TOKENS', default=3500, cast=int)

# ==============================================================================
# PROCUREMENT DOCUMENT EXTRACTION CONFIGURATION (SOFT-CODED)
# ==============================================================================
# Extraction method for PO/PR documents:
#   'tesseract' - Free OCR with regex pattern matching (recommended for cost)
#   'openai'    - GPT-4o structured extraction (better accuracy, costs $)
# Override via PROCUREMENT_EXTRACTION_METHOD env var
PROCUREMENT_EXTRACTION_METHOD = config(
    'PROCUREMENT_EXTRACTION_METHOD',
    default='tesseract',
).lower()

# Tesseract OCR language (for multi-language support)
PROCUREMENT_OCR_LANG = config('PROCUREMENT_OCR_LANG', default='eng')

# Maximum PDF file size for extraction (bytes) - soft-coded for easy tuning
PROCUREMENT_MAX_PDF_SIZE = int(config(
    'PROCUREMENT_MAX_PDF_SIZE',
    default=10 * 1024 * 1024,  # 10MB default
))

# Confidence threshold for auto-mapping vendors (0.0 - 1.0)
# Lower = more lenient matching, Higher = stricter matching
PROCUREMENT_VENDOR_MATCH_THRESHOLD = float(config(
    'PROCUREMENT_VENDOR_MATCH_THRESHOLD',
    default=0.7,  # 70% similarity required
))

# ==============================================================================
# PAYROLL WORKFLOW CONFIGURATION (SOFT-CODED)
# ==============================================================================
# Super-admin email: this user can unfreeze any master payroll file.
# Override via PAYROLL_WORKFLOW_SUPERADMIN_EMAIL env var.
PAYROLL_WORKFLOW_SUPERADMIN_EMAIL = config(
    'PAYROLL_WORKFLOW_SUPERADMIN_EMAIL',
    default='tanzeem.agra@rejlers.ae',
).lower()

# Comma-separated list of HR Manager emails that receive an in-app + email
# notification whenever a master payroll file is frozen.
# Add more recipients by updating this env var (no code change needed).
PAYROLL_FREEZE_NOTIFY_EMAILS = [
    e.strip().lower()
    for e in config(
        'PAYROLL_FREEZE_NOTIFY_EMAILS',
        default='sanglin.samuel@rejlers.ae',
    ).split(',')
    if e.strip()
]

# SLA thresholds (working days) per workflow stage.
# Approval Tracker highlights files exceeding these limits.
# Override any value via environment without a code change.
PAYROLL_TRACKER_SLA_DAYS = {
    'draft':            int(config('PAYROLL_SLA_DRAFT',            default=3)),
    'frozen':           int(config('PAYROLL_SLA_FROZEN',           default=2)),
    'hr_approved':      int(config('PAYROLL_SLA_HR_APPROVED',      default=3)),
    'finance_review':   int(config('PAYROLL_SLA_FINANCE_REVIEW',   default=3)),
    'finance_approved': int(config('PAYROLL_SLA_FINANCE_APPROVED', default=2)),
    'released':         None,   # terminal stage — no SLA
}

# ==============================================================================
# REPORT GENERATION CONFIGURATION (SOFT-CODED)
# ==============================================================================

# Company Branding for Reports
REPORT_COMPANY_NAME = config('REPORT_COMPANY_NAME', default='REJLERS ABU DHABI')
REPORT_COMPANY_SUBTITLE = config('REPORT_COMPANY_SUBTITLE', default='Engineering & Design Consultancy')
REPORT_COMPANY_WEBSITE = config('REPORT_COMPANY_WEBSITE', default='www.rejlers.com/ae')

# Report Colors (Hex values without #)
REPORT_PRIMARY_COLOR = config('REPORT_PRIMARY_COLOR', default='003366')  # Dark blue
REPORT_SECONDARY_COLOR = config('REPORT_SECONDARY_COLOR', default='FFA500')  # Orange
REPORT_TEXT_COLOR = config('REPORT_TEXT_COLOR', default='333333')
REPORT_BORDER_COLOR = config('REPORT_BORDER_COLOR', default='CCCCCC')

# Report Template Settings
REPORT_TITLE = config('REPORT_TITLE', default='P&ID DESIGN VERIFICATION REPORT')
REPORT_FOOTER_TEXT = config('REPORT_FOOTER_TEXT', default='CONFIDENTIAL ENGINEERING DOCUMENT')
REPORT_FOOTER_NOTE = config('REPORT_FOOTER_NOTE', default='This document is the property of {company}. Unauthorized distribution is prohibited.')

# Format footer note with company name
REPORT_FOOTER_NOTE_FORMATTED = REPORT_FOOTER_NOTE.format(company=REPORT_COMPANY_NAME)
# ==============================================================================
# EMAIL CONFIGURATION (AWS SES SMTP)
# ==============================================================================

# Email backend configuration
EMAIL_BACKEND = config('EMAIL_BACKEND', default='django.core.mail.backends.smtp.EmailBackend')

# AWS SES SMTP Configuration
# Note: ME-CENTRAL-1 region doesn't support SES SMTP, use US-EAST-1
EMAIL_HOST = config('EMAIL_HOST', default='email-smtp.us-east-1.amazonaws.com')
EMAIL_PORT = safe_cast_int(config('EMAIL_PORT', default='587'), 587)
EMAIL_USE_TLS = safe_cast_bool(config('EMAIL_USE_TLS', default='True'), True)
EMAIL_USE_SSL = safe_cast_bool(config('EMAIL_USE_SSL', default='False'), False)

# SMTP Credentials (from AWS SES - rejlers-radai IAM user - Production)
EMAIL_HOST_USER = config('EMAIL_HOST_USER', default='')  # SMTP Username - MUST be set via env var
EMAIL_HOST_PASSWORD = config('EMAIL_HOST_PASSWORD', default='')  # SMTP Password - MUST be set via env var

# From Email (using verified email temporarily)
DEFAULT_FROM_EMAIL = config('DEFAULT_FROM_EMAIL', default='tanzeem.agra@rejlers.ae')
SERVER_EMAIL = config('SERVER_EMAIL', default='tanzeem.agra@rejlers.ae')

# Email settings
EMAIL_TIMEOUT = 10  # Timeout in seconds
EMAIL_SUBJECT_PREFIX = config('EMAIL_SUBJECT_PREFIX', default='[RADAI] ')

# Email Verification Settings
EMAIL_VERIFICATION_REQUIRED = safe_cast_bool(config('EMAIL_VERIFICATION_REQUIRED', default='True'), True)
EMAIL_VERIFICATION_TOKEN_EXPIRY = safe_cast_int(config('EMAIL_VERIFICATION_TOKEN_EXPIRY', default='86400'), 86400)  # 24 hours

logger.debug("\n" + "=" * 60)
# print("EMAIL CONFIGURATION")
logger.debug("=" * 60)
logger.debug(f"Email Backend: {EMAIL_BACKEND}")
logger.debug(f"Email Host: {EMAIL_HOST}")
logger.debug(f"Email Port: {EMAIL_PORT}")
logger.debug(f"Use TLS: {EMAIL_USE_TLS}")
logger.debug(f"SMTP User Configured: {'Yes' if EMAIL_HOST_USER else 'No'}")
logger.debug(f"Default From Email: {DEFAULT_FROM_EMAIL}")
logger.debug("=" * 60 + "\n")

# ========================================================================
# Finance Module - Approval Team Email Addresses
# ========================================================================
FINANCE_EMAIL = config('FINANCE_EMAIL', default='khanabdullahomar886@gmail.com')
FINANCE_RICHA_EMAIL = config('FINANCE_RICHA_EMAIL', default='test.user1@rejlers.ae')
RICHA_EMAIL = FINANCE_RICHA_EMAIL  # Alias for backward compatibility
JAMAL_EMAIL = config('FINANCE_JAMAL_EMAIL', default='test.user2@rejlers.ae')
RAFAT_EMAIL = config('FINANCE_RAFAT_EMAIL', default='test.user3@rejlers.ae')
MOE_EMAIL = config('FINANCE_MOE_EMAIL', default='test.user4@rejlers.ae')
JARMO_EMAIL = config('FINANCE_JARMO_EMAIL', default='test.user5@rejlers.ae')
ANEEF_EMAIL = config('FINANCE_ANEEF_EMAIL', default='test.user6@rejlers.ae')
ALEKSI_EMAIL = config('FINANCE_ALEKSI_EMAIL', default='test.user7@rejlers.ae')
SHERWIN_EMAIL = config('FINANCE_SHERWIN_EMAIL', default='test.user8@rejlers.ae')
NIJUM_EMAIL = config('FINANCE_NIJUM_EMAIL', default='test.user9@rejlers.ae')
HR_ADMIN_EMAIL = config('FINANCE_HR_ADMIN_EMAIL', default='test.user10@rejlers.ae')

# ========================================================================
# Usage Tracking Configuration
# ========================================================================
# Enable/disable usage tracking globally
ENABLE_USAGE_TRACKING = safe_cast_bool(config('ENABLE_USAGE_TRACKING', default='True'), True)

# Data retention (days)
USAGE_LOG_RETENTION_DAYS = safe_cast_int(config('USAGE_LOG_RETENTION_DAYS', default='90'), 90)

# Cache TTL for summary data (seconds)
USAGE_CACHE_TTL = safe_cast_int(config('USAGE_CACHE_TTL', default='300'), 300)

logger.debug("\n" + "=" * 60)
logger.debug("USAGE TRACKING CONFIGURATION")
logger.debug("=" * 60)
logger.debug(f"Enabled: {ENABLE_USAGE_TRACKING}")
logger.debug(f"Log Retention: {USAGE_LOG_RETENTION_DAYS} days")
logger.debug(f"Cache TTL: {USAGE_CACHE_TTL} seconds")
logger.debug("=" * 60 + "\n")

# ========================================================================
# DISCIPLINE-BASED MODULE ACCESS CONFIGURATION (Soft-Coded RBAC)
# ========================================================================
# Maps user disciplines/departments to module access for 300+ concurrent users
# No code changes needed - update via Django admin or environment config
# Supports unlimited disciplines and modules through DisciplineAccessConfig

from apps.rbac.discipline_config import DisciplineAccessConfig

# Default soft-coded configuration (can be overridden via environment)
DISCIPLINE_MODULE_ACCESS = DisciplineAccessConfig.DEFAULT_DISCIPLINE_MODULES

logger.debug("\n" + "=" * 60)
logger.debug("DISCIPLINE-BASED ACCESS CONTROL (SOFT-CODED RBAC)")
logger.debug("=" * 60)
for module_code, config_dict in DISCIPLINE_MODULE_ACCESS.items():
    accessible_depts = config_dict.get('accessible_by_disciplines', [])
    logger.debug(f"  {module_code:25} → {len(accessible_depts)} department(s)")
logger.debug("=" * 60 + "\n")

# ========================================================================
# ROBUST QUEUE SERVICE CONFIGURATION
# ========================================================================
# Circuit breaker settings for Celery queue reliability
# Auto-fallback to sync processing if queue unavailable (300+ user support)

QUEUE_CIRCUIT_BREAKER_MAX_FAILURES = safe_cast_int(
    config('QUEUE_CIRCUIT_BREAKER_MAX_FAILURES', default='5'), 5
)
QUEUE_CIRCUIT_BREAKER_TIMEOUT = safe_cast_int(
    config('QUEUE_CIRCUIT_BREAKER_TIMEOUT', default='300'), 300
)
QUEUE_MAX_RETRIES = safe_cast_int(
    config('QUEUE_MAX_RETRIES', default='3'), 3
)

logger.debug("\n" + "=" * 60)
logger.debug("ROBUST QUEUE SERVICE (FALLBACK)")
logger.debug("=" * 60)
logger.debug(f"Circuit Breaker Max Failures: {QUEUE_CIRCUIT_BREAKER_MAX_FAILURES}")
logger.debug(f"Circuit Breaker Timeout: {QUEUE_CIRCUIT_BREAKER_TIMEOUT}s")
logger.debug(f"Max Retries: {QUEUE_MAX_RETRIES}")

# ========================================================================
# LOGGING
# ========================================================================
# Django's default logging only mails ADMINS on request-level 500s (which are
# unconfigured here), so unhandled exceptions were invisible in Railway's
# console output. This adds a console handler for django.request so
# tracebacks show up in `railway logs`.
# RotatingFileHandler opens its target file immediately at logging-config
# time and does not create missing parent directories itself — a fresh
# container/deploy with no logs/ dir yet would crash django.setup() before
# a single request is served. Guarantee the directory exists first.
os.makedirs(BASE_DIR / 'logs', exist_ok=True)
LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'formatters': {
        'verbose': {
            'format': '%(asctime)s %(levelname)s %(name)s: %(message)s',
        },
    },
    'handlers': {
        'console': {
            'class': 'logging.StreamHandler',
        },
        # 2026-08-28: with DEBUG=False even in local dev, an unhandled view
        # exception only ever reaches the browser as the generic "Server
        # Error (500)" page — no traceback. django.request already logged
        # the real traceback to console (ERROR level), but that's only
        # visible in whatever terminal happens to be running `manage.py
        # runserver`, which isn't always at hand when debugging remotely.
        # This mirrors the same ERROR-level log to a local file so the
        # actual traceback for any 500 is always readable afterward,
        # without needing to reproduce it live or dig through terminal
        # scrollback.
        'file': {
            'class': 'logging.handlers.RotatingFileHandler',
            'filename': str(BASE_DIR / 'logs' / 'django_errors.log'),
            'maxBytes': 5 * 1024 * 1024,   # 5 MB
            'backupCount': 3,
            'formatter': 'verbose',
        },
    },
    'loggers': {
        'django.request': {
            'handlers': ['console', 'file'],
            'level': 'ERROR',
            'propagate': False,
        },
        # 2026-09-08: the P&ID/Vision pipeline apps carry extensive
        # logger.info() diagnostic logging (Claude Vision token usage —
        # input/output/thinking/stop_reason — added specifically to prove
        # live whether "thinking" is consuming its budget on real runs;
        # see apps/pid_checker_v2/services/vision_extractor.py and
        # apps/pid_verification_v2/services/ai_analysis.py). CONFIRMED
        # LIVE this was being silently discarded: the root logger below
        # is WARNING, so isEnabledFor(logging.INFO) is False for every
        # module-level logger in this project that doesn't override it —
        # every one of those .info() calls executed and produced nothing
        # in console or django_errors.log, making the actual "no text
        # extracted" symptom unprovable from logs alone, exactly the
        # failure mode that logging was added to prevent. Scoped to just
        # these apps (rather than bumping the root logger to INFO) to
        # avoid flooding the log with third-party INFO chatter (boto3,
        # urllib3, django.db.backends, etc.).
        'apps.pid_checker_v2': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps.pid_verification_v2': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        'apps.instrument_io_workflow': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        # 2026-10-07: apps.electrical_comparison had the exact same bug
        # described above — it carries its own [ElecCompare]/
        # [ElectricalComparison] logger.info() diagnostic logging (page
        # skip decisions, Vision token usage, tag classification) but was
        # only ever added to INSTALLED_APPS, never to this per-app logger
        # list, so every one of those calls was silently discarded by the
        # root WARNING-level logger below — confirmed live: zero matching
        # entries in django_errors.log despite real extraction runs.
        'apps.electrical_comparison': {
            'handlers': ['console', 'file'],
            'level': 'INFO',
            'propagate': False,
        },
        # 2026-08-28 (same day, follow-up): django.request only fires for
        # exceptions that escape ALL the way up to Django's own exception
        # middleware. Plenty of view code in this project catches its own
        # exceptions and logs them via a plain module-level
        # logging.getLogger(__name__) call before returning a 500 Response
        # itself (see e.g. equipment_cross_check.py's cross_check()) — that
        # never touches django.request at all, so it never reached the file
        # above. Routing the root logger to the same file/console handlers
        # catches those too, without needing every module to opt in.
        '': {
            'handlers': ['console', 'file'],
            'level': 'WARNING',
        },
    },
}
logger.debug("=" * 60 + "\n")


# S3D controlled release: explicit local/operator configuration, no inferred grants.
import json as _s3d_json
S3D_RELEASE_AUTHORITY_USER_IDS = _s3d_json.loads(config('S3D_RELEASE_AUTHORITY_USER_IDS', default='[]'))
S3D_APPROVED_REFERENCE_SET_IDS = _s3d_json.loads(config('S3D_APPROVED_REFERENCE_SET_IDS', default='[]'))
S3D_DISPOSABLE_PILOT_TARGETS = _s3d_json.loads(config('S3D_DISPOSABLE_PILOT_TARGETS', default='[]'))
if not all(isinstance(value, list) for value in (S3D_RELEASE_AUTHORITY_USER_IDS, S3D_APPROVED_REFERENCE_SET_IDS, S3D_DISPOSABLE_PILOT_TARGETS)):
    raise ValueError('S3D governance configuration must use JSON arrays.')

# File server replica: optional dedicated private bucket for engineering project files (S3 replaces R:).
# Empty = replica files use the default storage below (private/file-replica in the main bucket, or local disk).
FILE_REPLICA_S3_BUCKET = config('FILE_REPLICA_S3_BUCKET', default='')
FILE_REPLICA_S3_REGION = config('FILE_REPLICA_S3_REGION', default='')
# RADAI-managed project files (Project Files in RADAI Intelligence).
# What project owners and members may do in their own project's folder: viewer | contributor | editor.
# contributor = upload files and create folders; renaming, moving and deleting stay with editors and administrators.
FILE_REPLICA_MEMBER_ACCESS = config('FILE_REPLICA_MEMBER_ACCESS', default='contributor')
# Build a new project's folder from the Project Setup Standard automatically when it is created.
FILE_REPLICA_AUTO_SETUP = config('FILE_REPLICA_AUTO_SETUP', default=True, cast=bool)
# RADAI Intelligence chat: skip a provider for a while after it reports no credit or a rate limit.
RADAI_PROVIDER_COOLDOWN = config('RADAI_PROVIDER_COOLDOWN', default=True, cast=bool)
# Characters of Word, Excel and text files given whole to Claude with one question. Larger sets are reduced to the best
# matching parts. Older 200K-token Claude models get at most 300,000.
RADAI_CLAUDE_ATTACHED_CHARS = config('RADAI_CLAUDE_ATTACHED_CHARS', default=1600000, cast=int)
# Claude sees the original PDFs and images (text, symbols, drawings, scans). Room for them in one question: tokens (USD 4 per
# million on Opus 5.5) and bytes. Claude reads about 1 million tokens, 600 PDF pages and 128 MB in one request.
RADAI_CLAUDE_VISUAL_FILES = config('RADAI_CLAUDE_VISUAL_FILES', default=True, cast=bool)
RADAI_CLAUDE_FILE_TOKENS = config('RADAI_CLAUDE_FILE_TOKENS', default=880000, cast=int)
RADAI_CLAUDE_FILE_BYTES = config('RADAI_CLAUDE_FILE_BYTES', default=80 * 1024 * 1024, cast=int)
# General chat uses this model, instead of its low-cost default model, for man-hour estimates and (RADAI_FILES_USE_CLAUDE)
# for every question about attached files.
RADAI_ESTIMATE_MODEL = config('RADAI_ESTIMATE_MODEL', default='claude-opus-5-5')
RADAI_FILES_USE_CLAUDE = config('RADAI_FILES_USE_CLAUDE', default=True, cast=bool)
# Gemini models tried last when the configured Gemini chat model cannot answer (comma-separated).
RADAI_GEMINI_BACKUP_CHAT_MODELS = [m.strip() for m in config('RADAI_GEMINI_BACKUP_CHAT_MODELS', default='gemini-3-flash-preview').split(',') if m.strip()]
# AI budgets per enterprise project (apps.ai_budget).
# Projects with no budget: 'allow' (default) or 'block' until an AI budget manager allocates one.
AI_BUDGET_WITHOUT_BUDGET = config('AI_BUDGET_WITHOUT_BUDGET', default='allow')
# Monthly USD cap for AI use not linked to an enterprise project (general chat, unlinked AI projects); blank = none.
_unassigned_cap = config('AI_BUDGET_UNASSIGNED_MONTHLY_USD', default='')
AI_BUDGET_UNASSIGNED_MONTHLY_USD = float(_unassigned_cap) if _unassigned_cap not in ('', None) else None
AI_BUDGET_ALERT_THRESHOLDS = [int(v) for v in config('AI_BUDGET_ALERT_THRESHOLDS', default='50,80,100').split(',') if v.strip()]
