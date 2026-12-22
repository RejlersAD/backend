"""HR-TA-01: HR-managed recruitment register, separate from employee identity."""
from django.db import transaction
from django.db.models import Prefetch
from rest_framework import filters, mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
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


# Recruitment pipeline order. Automatic moves only go forward; Rejected and Hired are never changed.
PIPELINE = ('Invited', 'Applied', 'Interview', 'Selected', 'Pending docs', 'Hired')


def advance_status(candidate, target, *, actor=None, request=None, reason=''):
    """Move a candidate forward in the pipeline when a recruitment step happens. Returns True if moved."""
    current = candidate.status
    if current in ('Rejected', 'Hired') or target not in PIPELINE:
        return False
    if current in PIPELINE and PIPELINE.index(current) >= PIPELINE.index(target):
        return False
    candidate.status = target
    candidate.save(update_fields=['status', 'updated_at'])
    audit(actor=actor if getattr(actor, 'is_authenticated', False) else None, action='recruitment.status',
          object_type='recruitment_candidate', object_id=candidate.pk, request=request,
          metadata={'label': f'Status: {current} → {target}' + (f' ({reason})' if reason else ''),
                    'status': target, 'previous_status': current})
    return True


def conversion_block(candidate):
    """Why this candidate cannot become an employee yet, or '' when HR may convert them.

    Agreed rule: available once HR has verified the pre-onboarding form, or when HR has set the
    status to Selected. A candidate converts once; afterwards the record links to the employee.
    """
    if candidate.employee_id or candidate.status == 'Hired':
        return 'This candidate has already been converted to an employee.'
    verified = any(item.kind == 'pre_onboarding' and item.state == 'verified' for item in candidate.form_invitations.all())
    if not verified and candidate.status != 'Selected':
        return 'Verify the pre-onboarding form, or set the status to Selected, before converting to an employee.'
    return ''


def employee_prefill(candidate):
    """Create Employee wizard fields from the candidate and their latest verified pre-onboarding form."""
    form = {}
    for invitation in candidate.form_invitations.all():
        if invitation.kind == 'pre_onboarding' and invitation.state == 'verified':
            latest = max(invitation.submissions.all(), key=lambda item: item.version, default=None)
            if latest:
                form = latest.data
    identity, contact = form.get('identity', {}), form.get('contact', {})
    first, _, last = candidate.name.strip().partition(' ')
    phone = ''.join(ch for ch in (contact.get('phone') or candidate.mobile or '') if ch.isdigit() or ch == '+')
    return {
        'first_name': identity.get('first_name') or first,
        'surname': identity.get('family_name') or last,
        'nationality': identity.get('nationality') or candidate.nationality,
        'mobile_phone': phone,
        'job_title_uae': candidate.position,
        'notes': f'Converted from recruitment candidate CAN-{candidate.pk:04d}.',
    }


def link_converted_candidate(candidate_id, employee, *, actor, request=None):
    """Called inside create_employee's transaction: mark the candidate Hired and link the employee."""
    try:
        candidate = RecruitmentCandidate.objects.select_for_update().get(pk=candidate_id)
    except (RecruitmentCandidate.DoesNotExist, TypeError, ValueError):
        raise ValidationError({'candidate_id': 'The candidate to convert no longer exists.'})
    block = conversion_block(candidate)
    if block:
        raise ValidationError({'candidate_id': block})
    candidate.employee, candidate.status = employee, 'Hired'
    candidate.save(update_fields=['employee', 'status', 'updated_at'])
    audit(actor=actor, action='recruitment.converted', object_type='recruitment_candidate', object_id=candidate.pk,
          request=request, metadata={'label': 'Converted to employee', 'employee_number': employee.employee_number})
    return candidate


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
    request_details = serializers.SerializerMethodField()
    candidates = serializers.SerializerMethodField()

    class Meta:
        model = RecruitmentOpening
        fields = ['id', 'title', 'department', 'location', 'source', 'source_id', 'source_url', 'last_seen_at', 'is_open',
                  'requisition', 'requisition_reference', 'positions', 'hiring_manager', 'target_join_date',
                  'created_at', 'updated_at', 'request_details', 'candidates']
        read_only_fields = ['id', 'source', 'source_id', 'source_url', 'last_seen_at', 'requisition',
                            'requisition_reference', 'created_at', 'updated_at', 'request_details', 'candidates']

    def get_request_details(self, opening):
        """The approved Man Power Request behind the position (HR-only endpoint)."""
        enquiry = opening.requisition if opening.requisition_id else None
        if not enquiry:
            return None
        details = enquiry.requisition_details if isinstance(enquiry.requisition_details, dict) else {}
        requester = enquiry.requester
        return {
            'reference': enquiry.reference, 'id': enquiry.pk,
            'requested_by': (requester.get_full_name() or requester.username) if requester else enquiry.name,
            'requested_at': enquiry.created_at, 'approved_at': enquiry.approved_at,
            'reason': details.get('reason') or '', 'reason_detail': details.get('reason_detail') or '',
            'justification': details.get('justification') or '', 'proposed_salary': details.get('proposed_salary') or '',
            'named_candidate': details.get('candidate') or '',
            'approvals': [{'label': stage.get('label'), 'approver': stage.get('decided_by_name') or stage.get('approver_name'),
                           'status': stage.get('status'), 'decided_at': stage.get('decided_at'),
                           'comment': stage.get('comment') or ''}
                          for stage in details.get('approval_stages') or []],
        }

    def get_candidates(self, opening):
        """Candidates in the pipeline for this position (matched on the position title)."""
        rows = RecruitmentCandidate.objects.filter(position__iexact=opening.title.strip()).order_by('-created_at')
        return [{'id': row.id, 'name': row.name, 'status': row.status} for row in rows[:50]]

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
    conversion = serializers.SerializerMethodField()

    class Meta:
        model = RecruitmentCandidate
        fields = ['id', 'reference', 'name', 'email', 'mobile', 'nationality',
                  'position', 'department', 'status', 'education', 'experience',
                  'skills', 'interview_notes', 'interview_outcome', 'created_at', 'updated_at', 'timeline',
                  'submitted_forms', 'documents', 'photo', 'cv_details', 'conversion']
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at', 'timeline']

    def get_conversion(self, obj):
        employee = obj.employee
        return {'allowed': not conversion_block(obj), 'reason': conversion_block(obj),
                'employee': {'id': str(employee.pk), 'user_id': employee.user_id, 'employee_number': employee.employee_number,
                             'name': employee.get_full_name()} if employee else None}

    def validate_status(self, value):
        current = self.instance.status if self.instance else None
        # 'Hired' is reached only by converting the candidate, and is then final.
        if value == 'Hired' and current != 'Hired':
            raise serializers.ValidationError('Use "Convert to Employee" to hire a candidate.')
        if current == 'Hired' and value != 'Hired':
            raise serializers.ValidationError('This candidate is already an employee; the status cannot change.')
        return value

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
        previous = getattr(serializer.instance, 'status', None)
        outcome_before = getattr(serializer.instance, 'interview_outcome', None)
        obj = serializer.save()
        if isinstance(obj, RecruitmentCandidate) and previous != obj.status:
            self.record_event(obj, 'updated', label=f'Status: {previous} \u2192 {obj.status} (changed by HR)',
                              action='recruitment.status', previous_status=previous)
            return
        if (isinstance(obj, RecruitmentCandidate) and obj.interview_outcome == 'suitable'
                and outcome_before != 'suitable'):
            # A suitable interview outcome is a selection decision.
            if advance_status(obj, 'Selected', actor=self.request.user, request=self.request,
                              reason='interview outcome: suitable'):
                return
        self.record_event(obj, 'updated')

    def record_event(self, obj, operation, *, label=None, action=None, previous_status=None):
        candidate = isinstance(obj, RecruitmentCandidate)
        audit(actor=self.request.user, action=action or f'recruitment.{operation}',
              object_type='recruitment_candidate' if candidate else 'recruitment_opening',
              object_id=obj.pk, request=self.request,
              metadata={'label': label or (f'Candidate {operation}' if candidate else f'Opening {operation}'),
                        **({'status': obj.status, 'interview_outcome': obj.interview_outcome} if candidate else {}),
                        **({'previous_status': previous_status} if previous_status else {})})


class RecruitmentCandidateViewSet(RegisterViewSet):
    queryset = RecruitmentCandidate.objects.select_related('employee').order_by('-created_at', '-pk').prefetch_related(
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
        if candidate.employee_id or candidate.status == 'Hired':
            raise ValidationError({'detail': 'This candidate has been converted to an employee, so the record is kept.'})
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


    @action(detail=True, methods=['get'], url_path='employee-prefill')
    def employee_prefill(self, request, pk=None):
        candidate = self.get_object()
        block = conversion_block(candidate)
        if block:
            raise ValidationError({'detail': block})
        return Response({'candidate': {'id': candidate.pk, 'reference': f'CAN-{candidate.pk:04d}', 'name': candidate.name},
                         'employee': employee_prefill(candidate)})


class RecruitmentOpeningViewSet(RegisterViewSet):
    @action(detail=False, methods=['get'], url_path='pending-requests')
    def pending_requests(self, request):
        """Man Power Requests still in approval, so HR sees what will become an open job and who it waits on."""
        from apps.core.enquiry_workflow import heal_unassigned_requisitions, requisition_stage_state
        from apps.core.models import Enquiry
        heal_unassigned_requisitions(actor=request.user)
        rows = []
        for enquiry in Enquiry.objects.filter(inquiry_type='talent_requisition', approval_status='pending').exclude(
                status__in=['resolved', 'closed', 'spam']).select_related('requester').order_by('-created_at')[:50]:
            details = enquiry.requisition_details if isinstance(enquiry.requisition_details, dict) else {}
            stages, index = requisition_stage_state(enquiry)
            stage = stages[index] if 0 <= index < len(stages) else {}
            rows.append({'id': enquiry.pk, 'reference': enquiry.reference,
                         'title': details.get('job_title') or enquiry.subject,
                         'department': details.get('req_department') or enquiry.department,
                         'positions': details.get('num_positions') or 1, 'requested_at': enquiry.created_at,
                         'requested_by': (enquiry.requester.get_full_name() or enquiry.requester.username)
                         if enquiry.requester else enquiry.name,
                         'waiting_on': stage.get('label') or '', 'approver': stage.get('approver_name') or '',
                         'step': index + 1, 'steps': len(stages)})
        return Response(rows)

    queryset = RecruitmentOpening.objects.select_related('requisition__requester').order_by('title', 'pk')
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
