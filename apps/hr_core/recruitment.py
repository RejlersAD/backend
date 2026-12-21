"""HR-TA-01: HR-managed recruitment register, separate from employee identity."""
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import filters, mixins, serializers, viewsets
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.exceptions import ValidationError

from .governance import audit, is_hr, role_codes
from .models import (HRAuditEvent, RecruitmentApplicationLink, RecruitmentCandidate, RecruitmentFormAttachment,
                     RecruitmentFormInvitation, RecruitmentFormSubmission, RecruitmentOpening)

# Deleting is narrower than editing: Super Admin, HR Manager and HR Admin only.
# The module route guard additionally requires the hr_management.delete grant.
RECRUITMENT_DELETE_ROLES = {'super_admin', 'hr_manager', 'hr_admin'}


def can_delete_recruitment(user):
    return bool(user and user.is_authenticated and (user.is_superuser or role_codes(user) & RECRUITMENT_DELETE_ROLES))


class RecruitmentHRPermission(BasePermission):
    message = 'Only authorized HR administrators can access recruitment records.'

    def has_permission(self, request, view):
        if not is_hr(request.user):
            return False
        if getattr(view, 'action', None) == 'destroy' and not can_delete_recruitment(request.user):
            self.message = 'Only Super Admin, HR Manager or HR Admin can delete recruitment records.'
            return False
        return True


class RecruitmentPagination(PageNumberPagination):
    page_size = 100


class OpeningSerializer(serializers.ModelSerializer):
    requisition_reference = serializers.SerializerMethodField()

    class Meta:
        model = RecruitmentOpening
        fields = ['id', 'title', 'department', 'location', 'source', 'source_id', 'source_url', 'last_seen_at', 'is_open',
                  'requisition', 'requisition_reference', 'positions', 'hiring_manager', 'target_join_date',
                  'created_at', 'updated_at']
        read_only_fields = ['id', 'source', 'source_id', 'source_url', 'last_seen_at', 'requisition',
                            'requisition_reference', 'created_at', 'updated_at']

    def get_requisition_reference(self, opening):
        return opening.requisition.reference if opening.requisition_id and opening.requisition else None

    def validate(self, attrs):
        if self.instance and self.instance.source == 'rejlers_careers' and {'title', 'location', 'is_open'} & set(attrs):
            raise ValidationError('Website positions are maintained by synchronization. Update the source vacancy or create a manual position.')
        return attrs


class CandidateSerializer(serializers.ModelSerializer):
    reference = serializers.SerializerMethodField()
    timeline = serializers.SerializerMethodField()
    submitted_forms = serializers.SerializerMethodField()
    documents = serializers.SerializerMethodField()
    photo = serializers.SerializerMethodField()
    cv_details = serializers.SerializerMethodField()

    class Meta:
        model = RecruitmentCandidate
        fields = ['id', 'reference', 'name', 'email', 'mobile', 'nationality',
                  'position', 'department', 'status', 'education', 'experience',
                  'skills', 'interview_notes', 'interview_outcome', 'created_at', 'updated_at', 'timeline',
                  'submitted_forms', 'documents', 'photo', 'cv_details']
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at', 'timeline']

    def submitted_source(self, obj):
        if not hasattr(obj, '_submitted_source'):
            from .recruitment_projection import submitted_source
            obj._submitted_source = submitted_source(obj)
        return obj._submitted_source

    def get_submitted_forms(self, obj):
        return self.submitted_source(obj)['submitted_forms']

    def get_documents(self, obj):
        return self.submitted_source(obj)['documents']

    def get_photo(self, obj):
        return self.submitted_source(obj)['photo']

    def get_cv_details(self, obj):
        return self.submitted_source(obj)['cv_details']

    def to_representation(self, instance):
        result = super().to_representation(instance)
        for key, value in self.submitted_source(instance)['projection'].items():
            if not result.get(key):
                result[key] = value
        return result

    def get_reference(self, obj):
        return f'CAN-{obj.pk:04d}'

    def get_timeline(self, obj):
        events = HRAuditEvent.objects.filter(object_type='recruitment_candidate', object_id=str(obj.pk)).order_by('-created_at')[:8]
        return [{'label': event.metadata.get('label', 'Candidate updated'), 'date': event.created_at} for event in events]


class RegisterViewSet(mixins.ListModelMixin, mixins.CreateModelMixin,
                      mixins.RetrieveModelMixin, mixins.UpdateModelMixin,
                      mixins.DestroyModelMixin, viewsets.GenericViewSet):
    permission_classes = [IsAuthenticated, RecruitmentHRPermission]
    pagination_class = RecruitmentPagination
    filter_backends = [filters.SearchFilter]
    http_method_names = ['get', 'post', 'patch', 'delete', 'head', 'options']

    @transaction.atomic
    def perform_create(self, serializer):
        obj = serializer.save()
        self.record_event(obj, 'created')

    @transaction.atomic
    def perform_update(self, serializer):
        obj = serializer.save()
        self.record_event(obj, 'updated')

    def record_event(self, obj, operation):
        candidate = isinstance(obj, RecruitmentCandidate)
        audit(actor=self.request.user, action=f'recruitment.{operation}',
              object_type='recruitment_candidate' if candidate else 'recruitment_opening',
              object_id=obj.pk, request=self.request,
              metadata={'label': f'Candidate {operation}' if candidate else f'Opening {operation}',
                        **({'status': obj.status, 'interview_outcome': obj.interview_outcome} if candidate else {})})


class RecruitmentCandidateViewSet(RegisterViewSet):
    queryset = RecruitmentCandidate.objects.all().order_by('-created_at', '-pk').prefetch_related(
        'form_invitations', Prefetch('form_invitations__submissions',
            queryset=RecruitmentFormSubmission.objects.order_by('-created_at', '-pk').prefetch_related(
                Prefetch('attachments', queryset=RecruitmentFormAttachment.objects.defer('content')))))
    serializer_class = CandidateSerializer
    search_fields = ['name', 'email', 'position', 'department']

    @transaction.atomic
    def perform_destroy(self, instance):
        """Erase the candidate with their online forms, CV and photo (agreed: permanent)."""
        candidate = RecruitmentCandidate.objects.select_for_update().get(pk=instance.pk)
        invitations = RecruitmentFormInvitation.objects.filter(candidate=candidate)
        if invitations.filter(kind='pre_onboarding', state='verified').exists():
            # Verified pre-onboarding data is the hand-off into employee onboarding.
            raise ValidationError({'detail': 'This candidate\'s pre-onboarding form has been verified and handed '
                                             'to onboarding, so the record cannot be deleted.'})
        counts = {'forms': invitations.count(),
                  'documents': RecruitmentFormAttachment.objects.filter(invitation__in=invitations).count()}
        reference = f'CAN-{candidate.pk:04d}'
        pk = candidate.pk
        RecruitmentFormSubmission.objects.filter(invitation__in=invitations).delete()
        RecruitmentFormAttachment.objects.filter(invitation__in=invitations).delete()
        invitations.delete()
        candidate.delete()
        # No personal details in the audit trail: reference and counts only.
        audit(actor=self.request.user, action='recruitment.deleted', object_type='recruitment_candidate',
              object_id=pk, request=self.request,
              metadata={'label': 'Candidate deleted', 'reference': reference, **counts})


class RecruitmentOpeningViewSet(RegisterViewSet):
    queryset = RecruitmentOpening.objects.all().order_by('title', 'pk')
    serializer_class = OpeningSerializer
    search_fields = ['title', 'department']

    @transaction.atomic
    def perform_destroy(self, instance):
        opening = RecruitmentOpening.objects.select_for_update().get(pk=instance.pk)
        if opening.requisition_id or opening.source == 'requisition':
            raise ValidationError({'detail': 'This position was created by an approved man power request, so it '
                                             'is kept with the approval history. Close it instead.'})
        if opening.source != 'manual':
            raise ValidationError({'detail': 'Website positions come back on the next sync. Close the position '
                                             'instead, or remove it from the careers website.'})
        if (RecruitmentApplicationLink.objects.filter(opening=opening).exists()
                or RecruitmentFormInvitation.objects.filter(opening=opening).exists()):
            raise ValidationError({'detail': 'Candidates have applied to this position or have an application link '
                                             'for it. Close it instead.'})
        pk, title = opening.pk, opening.title
        opening.delete()
        audit(actor=self.request.user, action='recruitment.deleted', object_type='recruitment_opening',
              object_id=pk, request=self.request, metadata={'label': 'Opening deleted', 'title': title})
