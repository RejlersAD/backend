from django.urls import path

from . import insight_views, views

urlpatterns = [
    path('me/', views.MyAccessView.as_view()),
    path('budgets/', views.BudgetListView.as_view()),
    path('budgets/<int:project_id>/', views.BudgetDetailView.as_view()),
    path('workspaces/<int:workspace_id>/', views.WorkspaceBudgetView.as_view()),
    path('dedicated-keys/', views.DedicatedKeyView.as_view()),
    path('dedicated-keys/<uuid:credential_id>/', views.DedicatedKeyView.as_view()),
    path('dedicated-keys/<uuid:credential_id>/projects/', insight_views.DedicatedKeyCandidatesView.as_view()),
    path('workspaces/<int:workspace_id>/utilisation/', insight_views.WorkspaceUtilisationView.as_view()),
]
