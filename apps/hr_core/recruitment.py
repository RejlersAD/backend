"""HR-TA-01: HR-managed recruitment register, separate from employee identity."""
from datetime import date

from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import filters, mixins, serializers, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.exceptions import PermissionDenied, ValidationError

from .governance import audit, is_hr, role_codes
from .hiring_progress import HiringProgressMixin
from .joining_watch import JoiningWatchMixin
from .opening_progress import key as title_key, opening_progress, people_by_title
from .recruitment_status import (ENDED, HIRED, NEW_CANDIDATE, OFFER_OPEN, PIPELINE, STATUSES, status_block, status_note,
                                 status_options)
from .models import (HRAuditEvent, RecruitmentApplicationLink, RecruitmentCandidate, RecruitmentFormAttachment,
                     RecruitmentFormInvitation, RecruitmentFormSubmission, RecruitmentOpening)

# Deleting is narrower than editing: Super Admin, HR Manager and HR Admin only.
# The module route guard additionally requires the hr_management.delete grant.
RECRUITMENT_DELETE_ROLES = {'super_admin', 'hr_manager', 'hr_admin'}


def can_delete_recruitment(user):
    return bool(user and user.is_authenticated and (user.is_superuser or role_codes(user) & RECRUITMENT_DELETE_ROLES))



def advance_status(candidate, target, *, actor=None, request=None, reason=''):
    """Move a candidate forward in the pipeline when a recruitment step happens. Returns True if moved.

    Never backwards, never out of Rejected or a withdrawal, and never past an approval or offer that is still open.
    """
    current = candidate.status
    if current == 'Rejected' or current in ENDED or current in OFFER_OPEN or target not in PIPELINE:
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
    status to Selected or Offer Accepted. While an approval or offer is open, the answer comes first.
    A candidate converts once; afterwards the record links to the employee.
    """
    if candidate.employee_id or candidate.status in HIRED:
        return 'This candidate has already been converted to an employee.'
    if candidate.status in ENDED:
        return f'This candidate is recorded as {candidate.status}.'
    if candidate.status in OFFER_OPEN:
        return f'This candidate is at {candidate.status}. Set Offer Accepted before converting to an employee.'
    verified = any(item.kind == 'pre_onboarding' and item.state == 'verified' for item in candidate.form_invitations.all())
    if not verified and candidate.status not in ('Selected', 'Offer Accepted'):
        return 'Verify the pre-onboarding form, or set the status to Selected, before converting to an employee.'
    return ''


def verified_pre_onboarding(candidate):
    """Answers from the candidate's latest verified pre-onboarding form, or {}."""
    form = {}
    for invitation in candidate.form_invitations.all():
        if invitation.kind == 'pre_onboarding' and invitation.state == 'verified':
            latest = max(invitation.submissions.all(), key=lambda item: item.version, default=None)
            if latest:
                form = latest.data
    return form


def employee_prefill(candidate):
    """Create Employee wizard fields from the candidate and their latest verified pre-onboarding form."""
    form = verified_pre_onboarding(candidate)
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


def follow_onboarding(record):
    """Keep a hired candidate in step with their onboarding case: Onboarding once it starts, Joined once it is done."""
    if not record.canonical_employee_id or record.status in ('initiated', 'cancelled'):
        return
    joined = record.status == 'completed' and record.joining_date and record.joining_date <= timezone.localdate()
    for candidate in RecruitmentCandidate.objects.filter(employee_id=record.canonical_employee_id,
                                                         status__in=('Hired', 'Onboarding')):
        advance_status(candidate, 'Joined' if joined else 'Onboarding',
                       reason='onboarding completed' if joined else 'onboarding started')


def link_converted_candidate(candidate_id, employee, *, actor, request=None):
    """Called inside create_employee's transaction: mark the candidate Hired and link the employee."""
    try:
        candidate = RecruitmentCandidate.objects.select_for_update().get(pk=candidate_id)
    except (RecruitmentCandidate.DoesNotExist, TypeError, ValueError):
        raise ValidationError({'candidate_id': 'The candidate to convert no longer exists.'})
    block = conversion_block(candidate)
    if block:
        raise ValidationError({'candidate_id': block})
    # The wizard has no date-of-birth field; carry the verified answer over instead of losing it.
    born = verified_pre_onboarding(candidate).get('identity', {}).get('birth_date')
    if born and not employee.date_of_birth:
        employee.date_of_birth = date.fromisoformat(born)
        employee.save(update_fields=['date_of_birth', 'updated_at'])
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
    progress = serializers.SerializerMethodField()
    positions = serializers.IntegerField(min_value=1, max_value=500, required=False)

    class Meta:
        model = RecruitmentOpening
        fields = ['id', 'title', 'department', 'location', 'source', 'source_id', 'source_url', 'last_seen_at', 'is_open',
                  'requisition', 'requisition_reference', 'positions', 'hiring_manager', 'target_join_date',
                  'created_at', 'updated_at', 'request_details', 'candidates', 'progress']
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
                           'comment': stage.get('comment') or '', 'changes': stage.get('changes') or []}
                          for stage in details.get('approval_stages') or []],
        }

    def get_candidates(self, opening):
        """Candidates in the pipeline for this position (matched on the position title)."""
        return [{'id': row.id, 'name': row.name, 'status': row.status} for row in self._people(opening)[0][:50]]

    def _people(self, opening):
        if '_people' not in self.context:
            self.context['_people'] = people_by_title()
        people, same_title = self.context['_people']
        return people.get(title_key(opening.title), []), same_title

    def get_progress(self, opening):
        return opening_progress(opening, *self._people(opening))

    def get_requisition_reference(self, opening):
        return opening.requisition.reference if opening.requisition_id and opening.requisition else None

    def validate(self, attrs):
        opening = self.instance
        if opening and opening.requisition_id and attrs.get('positions', opening.positions) != opening.positions:
            raise ValidationError({'detail': 'The number of people was approved in the man power request. '
                                             'Send a new request to change it.'})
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
    status = serializers.ChoiceField(choices=STATUSES, default='Applied')
    status_options = serializers.SerializerMethodField()

    class Meta:
        model = RecruitmentCandidate
        fields = ['id', 'reference', 'name', 'email', 'mobile', 'nationality',
                  'position', 'department', 'status', 'education', 'experience',
                  'skills', 'interview_notes', 'interview_outcome', 'created_at', 'updated_at', 'timeline',
                  'submitted_forms', 'documents', 'photo', 'cv_details', 'conversion',
                  'status_options']
        read_only_fields = ['id', 'reference', 'created_at', 'updated_at', 'timeline']

    def get_conversion(self, obj):
        employee = obj.employee
        return {'allowed': not conversion_block(obj), 'reason': conversion_block(obj),
                'employee': {'id': str(employee.pk), 'user_id': employee.user_id, 'employee_number': employee.employee_number,
                             'name': employee.get_full_name()} if employee else None}

    def validate_status(self, value):
        if self.instance:
            message = status_block(self.instance, value)[1]
            note = status_note(self.instance.status, value)
            if not message and value != self.instance.status and note and note['required']:
                message = 'Change this status from the Status list, so the approval is recorded with it.'
        elif value in HIRED:
            message = 'Use "Convert to Employee" to hire a candidate.'
        else:
            message = '' if value in NEW_CANDIDATE else f'Save the candidate first, then move them to {value}.'
        if message:
            raise serializers.ValidationError(message)
        return value

    def get_status_options(self, obj):
        request = self.context.get('request')
        if '_can_reject' not in self.context:
            from apps.rbac.action_policy import request_action_allowed
            self.context['_can_reject'] = bool(request and request_action_allowed(request, 'hr_management', 'approve'))
        return status_options(obj, can_reject=self.context['_can_reject'])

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


class RecruitmentCandidateViewSet(HiringProgressMixin, JoiningWatchMixin, RegisterViewSet):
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
        if candidate.employee_id or candidate.status in HIRED:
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


    @action(detail=True, methods=['post'], url_path='status')
    def change_status(self, request, pk=None):
        """Move a candidate to another status, following the pipeline rules, with a note where one is asked for."""
        target, note = str(request.data.get('status') or ''), ' '.join(str(request.data.get('note') or '').split())[:200]
        with transaction.atomic():
            candidate = RecruitmentCandidate.objects.select_for_update().get(pk=self.get_object().pk)
            previous = candidate.status
            if request.data.get('from') not in (None, previous):
                raise ValidationError({'detail': f'This candidate was moved to {previous} in the meantime. Refresh and try again.'})
            message = status_block(candidate, target)[1]
            if message:
                raise ValidationError({'detail': message})
            asked = status_note(previous, target)
            if asked and asked['required'] and not note:
                raise ValidationError({'detail': f"{asked['label']} is required for {target}."})
            if target != previous:
                candidate.status = target
                candidate.save(update_fields=['status', 'updated_at'])
                label = f'Status: {previous} \u2192 {target} (changed by HR)'
                if asked and note:
                    label += f". {asked['label']}: {note}"
                self.record_event(candidate, 'updated', label=label, action='recruitment.status', previous_status=previous)
        return Response(self.get_serializer(self.get_queryset().get(pk=candidate.pk)).data)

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
        from apps.core.enquiry_workflow import (
            can_approve_enquiry, heal_unassigned_requisitions, requisition_stage_is_stuck, requisition_stage_state,
        )
        from apps.core.hr_help_desk import can_use_help_desk
        from apps.core.models import Enquiry
        heal_unassigned_requisitions(actor=request.user)
        rows = []
        may_change = can_use_help_desk(request.user, 'update')
        for enquiry in Enquiry.objects.filter(inquiry_type='talent_requisition', approval_status='pending').exclude(
                status__in=['resolved', 'closed', 'spam']).select_related('requester').order_by('created_at'):
            details = enquiry.requisition_details if isinstance(enquiry.requisition_details, dict) else {}
            stages, index = requisition_stage_state(enquiry)
            stage = stages[index] if 0 <= index < len(stages) else {}
            # The current step has been waiting since the step before it was decided.
            before = parse_datetime(str(stages[index - 1].get('decided_at') or '')) if 0 < index <= len(stages) else None
            stuck = requisition_stage_is_stuck(enquiry)
            rows.append({'id': enquiry.pk, 'reference': enquiry.reference,
                         'title': details.get('job_title') or enquiry.subject,
                         'department': details.get('req_department') or enquiry.department,
                         'positions': details.get('num_positions') or 1, 'requested_at': enquiry.created_at,
                         'requested_by': (enquiry.requester.get_full_name() or enquiry.requester.username)
                         if enquiry.requester else enquiry.name,
                         'waiting_on': stage.get('label') or '', 'approver': stage.get('approver_name') or '',
                         'approver_left': stuck, 'can_change_approver': stuck and may_change,
                         'waiting_days': max(0, (timezone.now() - (before or enquiry.created_at)).days),
                         'can_approve': can_approve_enquiry(request.user, enquiry),
                         'step': index + 1, 'steps': len(stages)})
        return Response(rows)

    @action(detail=False, methods=['get', 'post'], url_path=r'pending-requests/(?P<request_id>\d+)/set-approver')
    def set_approver(self, request, request_id=None):
        """Give an approval step to someone else when its approver has left. HR team only."""
        from apps.core.enquiry_workflow import (
            _requester_manager, _user_label, replace_requisition_approver, requisition_approver_choices,
            requisition_stage_is_stuck,
        )
        from apps.core.hr_help_desk import can_use_help_desk
        from apps.core.models import Enquiry
        if not can_use_help_desk(request.user, 'update'):
            raise PermissionDenied('Only the HR team can change who approves a man power request.')
        enquiry = get_object_or_404(Enquiry, pk=request_id, inquiry_type='talent_requisition')
        if request.method == 'POST':
            try:
                enquiry = replace_requisition_approver(enquiry, actor=request.user, reason=request.data.get('reason'),
                                                       approver_id=request.data.get('approver'))
            except ValueError as problem:
                raise ValidationError({'detail': str(problem)})
            return Response({'approver': _user_label(enquiry.assigned_to)})
        if not requisition_stage_is_stuck(enquiry):
            raise ValidationError({'detail': 'This request no longer needs a new approver.'})
        manager = _requester_manager(enquiry)
        people = [{'id': user.pk, 'name': _user_label(user), 'title': user.rbac_profile.job_title or '',
                   'department': user.rbac_profile.department or '', 'suggested': bool(manager and manager.pk == user.pk)}
                  for user in requisition_approver_choices(enquiry, actor=request.user)]
        return Response(sorted(people, key=lambda row: (not row['suggested'], row['name'].lower())))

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
