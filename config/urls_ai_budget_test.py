from django.urls import include, path

urlpatterns = [
    path('api/v1/rbac/', include('apps.rbac.urls')),
    path('api/v1/ai-workspaces/', include('apps.core.ai_workspace_urls')),
    path('api/v1/projects/', include('apps.core.project_urls')),
    path('api/v1/file-replica/', include('apps.file_replica.urls')),
    path('api/v1/ai-budgets/', include('apps.ai_budget.urls')),
]
