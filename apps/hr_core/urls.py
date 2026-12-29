from django.urls import include, path, re_path
from rest_framework.routers import DefaultRouter
from .help_desk import (
    HelpDeskAccessView, HelpDeskDetailView, HelpDeskListView, HelpDeskPassView, HelpDeskTalentAcquisitionView,
    HelpDeskReplyView, HelpDeskReportFileView, HelpDeskReportView, HelpDeskResolveView, HelpDeskSummaryView,
)
from .recruitment import RecruitmentCandidateViewSet, RecruitmentOpeningViewSet
from .recruitment_forms import PreOnboardingQueueView, RecruitmentInvitationsView, RecruitmentInvitationCommandView, RecruitmentFormReviewView, RecruitmentFormExportView, RecruitmentFormSchemaView
from .recruitment_sync import RecruitmentPositionSyncView
from .recruitment_public_links import RecruitmentApplicationLinksView, RecruitmentApplicationLinkRevokeView
from .recruitment_cv import RecruitmentAttachmentView, RecruitmentCandidatePhotoView

from .assigned_approvals import AssignedApprovalsView
from .views import (
    ContinuousFeedbackViewSet,
    DevelopmentActionViewSet,
    DevelopmentPlanViewSet,
    EmployeeIdentityAliasViewSet,
    EmployeeMasterViewSet,
    EmployeeServiceRequestViewSet,
    HRWorkflowDefinitionViewSet,
    HRWorkflowInstanceViewSet,
    HRWorkflowStageViewSet,
    GoalCheckInViewSet,
    OvertimeRequestViewSet,
    PerformanceCycleViewSet,
    PerformanceGoalViewSet,
    PerformanceReviewViewSet,
    PromotionCaseViewSet,
    ShiftAssignmentViewSet,
    ShiftRosterViewSet,
    SuccessionCandidateViewSet,
    SuccessionPlanViewSet,
    TalentAssessmentViewSet,
    WorkShiftViewSet,
    HRAssistantViewSet,
    HRAuditEventViewSet,
    HRConsentRecordViewSet,
    HRPolicyDocumentViewSet,
    HRPrivacyRequestViewSet,
    HRRetentionPolicyViewSet,
    MicrosoftGraphConnectionViewSet,
    MicrosoftGraphUserLinkViewSet,
    SelfServiceWorkspaceViewSet,
)

router = DefaultRouter()
router.register(r'recruitment-candidates', RecruitmentCandidateViewSet, basename='hr-recruitment-candidate')
router.register(r'recruitment-openings', RecruitmentOpeningViewSet, basename='hr-recruitment-opening')
router.register(r'employees', EmployeeMasterViewSet, basename='hr-employee')
router.register(r'identity-aliases', EmployeeIdentityAliasViewSet, basename='hr-identity-alias')
router.register(r'workflow-definitions', HRWorkflowDefinitionViewSet, basename='hr-workflow-definition')
router.register(r'workflow-stages', HRWorkflowStageViewSet, basename='hr-workflow-stage')
router.register(r'workflows', HRWorkflowInstanceViewSet, basename='hr-workflow')
router.register(r'performance-cycles', PerformanceCycleViewSet, basename='hr-performance-cycle')
router.register(r'goals', PerformanceGoalViewSet, basename='hr-goal')
router.register(r'goal-check-ins', GoalCheckInViewSet, basename='hr-goal-check-in')
router.register(r'performance-reviews', PerformanceReviewViewSet, basename='hr-performance-review')
router.register(r'continuous-feedback', ContinuousFeedbackViewSet, basename='hr-continuous-feedback')
router.register(r'development-plans', DevelopmentPlanViewSet, basename='hr-development-plan')
router.register(r'development-actions', DevelopmentActionViewSet, basename='hr-development-action')
router.register(r'talent-assessments', TalentAssessmentViewSet, basename='hr-talent-assessment')
router.register(r'succession-plans', SuccessionPlanViewSet, basename='hr-succession-plan')
router.register(r'succession-candidates', SuccessionCandidateViewSet, basename='hr-succession-candidate')
router.register(r'promotion-cases', PromotionCaseViewSet, basename='hr-promotion-case')
router.register(r'work-shifts', WorkShiftViewSet, basename='hr-work-shift')
router.register(r'shift-rosters', ShiftRosterViewSet, basename='hr-shift-roster')
router.register(r'shift-assignments', ShiftAssignmentViewSet, basename='hr-shift-assignment')
router.register(r'overtime-requests', OvertimeRequestViewSet, basename='hr-overtime-request')
router.register(r'service-requests', EmployeeServiceRequestViewSet, basename='hr-service-request')
router.register(r'self-service-workspace', SelfServiceWorkspaceViewSet, basename='hr-self-service-workspace')
router.register(r'microsoft-graph-connections', MicrosoftGraphConnectionViewSet, basename='hr-microsoft-graph-connection')
router.register(r'microsoft-graph-user-links', MicrosoftGraphUserLinkViewSet, basename='hr-microsoft-graph-user-link')
router.register(r'policies', HRPolicyDocumentViewSet, basename='hr-policy')
router.register(r'assistant', HRAssistantViewSet, basename='hr-assistant')
router.register(r'audit-events', HRAuditEventViewSet, basename='hr-audit-event')
router.register(r'consents', HRConsentRecordViewSet, basename='hr-consent')
router.register(r'privacy-requests', HRPrivacyRequestViewSet, basename='hr-privacy-request')
router.register(r'retention-policies', HRRetentionPolicyViewSet, basename='hr-retention-policy')

urlpatterns = [
    path('help-desk/', HelpDeskListView.as_view(), name='hr-help-desk'),
    path('help-desk/access/', HelpDeskAccessView.as_view(), name='hr-help-desk-access'),
    path('help-desk/summary/', HelpDeskSummaryView.as_view(), name='hr-help-desk-summary'),
    path('help-desk/report/', HelpDeskReportView.as_view(), name='hr-help-desk-report'),
    re_path(r'^help-desk/report/(?P<extension>pdf|xlsx)/$', HelpDeskReportFileView.as_view(), name='hr-help-desk-report-file'),
    path('help-desk/<int:pk>/', HelpDeskDetailView.as_view(), name='hr-help-desk-detail'),
    path('help-desk/<int:pk>/reply/', HelpDeskReplyView.as_view(), name='hr-help-desk-reply'),
    path('help-desk/<int:pk>/resolve/', HelpDeskResolveView.as_view(), name='hr-help-desk-resolve'),
    path('help-desk/<int:pk>/pass/', HelpDeskPassView.as_view(), name='hr-help-desk-pass'),
    path('help-desk/<int:pk>/talent-acquisition/', HelpDeskTalentAcquisitionView.as_view(),
         name='hr-help-desk-talent-acquisition'),
    path('assigned-approvals/', AssignedApprovalsView.as_view({'get': 'list'}), name='hr-assigned-approvals'),
    path('recruitment-position-sync/', RecruitmentPositionSyncView.as_view()),
    path('recruitment-application-links/', RecruitmentApplicationLinksView.as_view()),
    path('recruitment-application-links/<int:pk>/revoke/', RecruitmentApplicationLinkRevokeView.as_view()),
    path('recruitment-forms/', RecruitmentInvitationsView.as_view()),
    path('recruitment-forms/pre-onboarding/', PreOnboardingQueueView.as_view()),
    path('recruitment-forms/schema/<str:kind>/', RecruitmentFormSchemaView.as_view()),
    path('recruitment-forms/<int:pk>/attachments/<int:attachment>/', RecruitmentAttachmentView.as_view()),
    path('recruitment-candidates/<int:pk>/photo/', RecruitmentCandidatePhotoView.as_view()),
    path('recruitment-forms/<int:pk>/command/', RecruitmentInvitationCommandView.as_view()),
    path('recruitment-forms/<int:pk>/review/', RecruitmentFormReviewView.as_view()),
    path('recruitment-forms/<int:pk>/export/<int:version>/', RecruitmentFormExportView.as_view()),
    path('', include(router.urls)),
]
