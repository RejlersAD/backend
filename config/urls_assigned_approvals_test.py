"""The real HR, payroll and role routes behind the real module guard, as config.urls binds them."""
from django.urls import include, path

from apps.rbac.route_guard import secure_module_endpoints

urlpatterns = [
    path('api/v1/hr/', include('apps.hr_core.urls')),
    path('api/v1/payroll/', include('apps.payroll.urls')),
    path('api/v1/payroll-engine/', include('apps.payroll_engine.urls')),
    path('api/v1/onboarding/', include('apps.onboarding.urls')),
    path('api/v1/site-visits/', include('apps.site_visits.urls')),
    path('api/v1/rbac/', include('apps.rbac.urls')),
]
secure_module_endpoints(urlpatterns)
