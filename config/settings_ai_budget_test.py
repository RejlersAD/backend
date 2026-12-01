"""AI budget integration checks: private SQLite database and caches, real RBAC, never live data."""
from .settings_file_replica_test import *  # noqa: F403

ROOT_URLCONF = 'config.urls_ai_budget_test'
CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'ai-budget-tests'}}
RADAI_GEMINI_BACKUP_CHAT_MODELS = []
AI_BUDGET_WITHOUT_BUDGET = 'allow'
AI_BUDGET_UNASSIGNED_MONTHLY_USD = None
AI_BUDGET_ALERT_THRESHOLDS = [50, 80, 100]
INSTALLED_APPS = [*INSTALLED_APPS, *[app for app in ('apps.ai_budget',) if app not in INSTALLED_APPS]]  # noqa: F405
