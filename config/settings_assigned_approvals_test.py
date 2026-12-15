"""Guarded-route tests for approvers outside HR. Kept apart from settings_release_test because
binding the module guard changes the shared route tables of the whole test process."""
from .settings_release_test import *  # noqa: F403

INSTALLED_APPS = [*INSTALLED_APPS, *[app for app in ('apps.site_visits',) if app not in INSTALLED_APPS]]  # noqa: F405
ROOT_URLCONF = 'config.urls_assigned_approvals_test'
