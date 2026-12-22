"""4.7 HR Help Desk API: HR's workspace over the existing enquiries of type 'hr' and
Man Power Requests ('talent_requisition'). A Man Power Request keeps its own approval chain
(/requisition-approvals/<id>); the desk shows it, and HR follows it up once it is decided.

Every view needs the Human Resources module action (route guard) and the stricter
HR Help Desk check below. Employees keep using /enquiry/mine/.
"""
import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.mail import EmailMessage
from django.db import transaction
from django.db.models import Case, Count, IntegerField, Q, When
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import hr_help_desk as desk
from apps.core.enquiry_workflow import add_response, notify_enquiry_assignment, propose_resolution
from apps.core.models import Enquiry, EnquiryActivity
from apps.core.views_enquiry import ENQUIRY_CONFIG, _serialize_enquiry
from apps.hr_core import help_desk_report
from apps.hr_core.governance import audit

logger = logging.getLogger(__name__)

# Man Power Requests are filtered as one more topic on the desk.
MANPOWER_TOPIC = 'manpower'

# 'resolved' and 'closed' are only reached through the resolution workflow.
EDITABLE_STATUSES = ('in_progress', 'waiting_user', 'spam')


class IsHRHelpDesk(BasePermission):
    message = 'Only HR Help Desk staff can open HR enquiries.'

    def has_permission(self, request, view):
        return desk.can_use_help_desk(request.user, 'read' if request.method in ('GET', 'HEAD') else 'update')


def _queue():
    return Enquiry.objects.filter(inquiry_type__in=desk.HR_DESK_TYPES).select_related(
        'requester', 'requester__rbac_profile', 'assigned_to', 'approved_by')


def _open(queryset):
    return queryset.exclude(status__in=desk.COMPLETED_STATUSES)


def _views(queryset, user, now):
    """The named queues. Counts and lists share these, so a tile always matches its list."""
    active = _open(queryset)
    return {
        # HR's turn: everything open that is not waiting for the employee.
        'action': active.exclude(status__in=desk.WAITING_STATUSES),
        'open': active,
        'new': active.filter(first_response_at__isnull=True),
        'unassigned': active.filter(assigned_to__isnull=True),
        'waiting': active.filter(status__in=desk.WAITING_STATUSES),
        'overdue': queryset.filter(due_at__lt=now).exclude(status__in=desk.waiting_or_done()),
        'mine': active.filter(assigned_to=user),
        'completed': queryset.filter(status__in=('resolved', 'closed')),
        'all': queryset,
    }


def _person(user):
    return {'id': user.pk, 'name': user.get_full_name() or user.username}


def _row(enquiry):
    data = _serialize_enquiry(enquiry)
    for key in ('source_ip', 'user_agent', 'admin_notes', 'message'):
        data.pop(key, None)
    return data


def _detail(enquiry):
    data = _serialize_enquiry(enquiry, detail=True, include_internal=True)
    for key in ('source_ip', 'user_agent') if desk.is_manpower_request(enquiry) else ('source_ip', 'user_agent', 'requisition'):
        data.pop(key, None)
    data['is_manpower'] = desk.is_manpower_request(enquiry)
    data['awaiting_approval'] = desk.awaiting_approval(enquiry)
    if data['is_manpower']:
        from .models import RecruitmentOpening
        opening = RecruitmentOpening.objects.filter(requisition=enquiry).only('pk', 'title', 'is_open').first()
        data['talent_opening'] = ({'id': opening.pk, 'title': opening.title, 'is_open': opening.is_open}
                                  if opening else None)
        data['can_move_to_talent'] = enquiry.approval_status == 'approved'
    profile = getattr(enquiry.requester, 'rbac_profile', None) if enquiry.requester else None
    data['employee'] = {
        'employee_id': profile.employee_id, 'department': profile.department, 'job_title': profile.job_title,
    } if profile else None
    data['other_enquiries'] = [
        {'id': row.pk, 'reference': row.reference, 'subject': row.subject, 'status': row.status,
         'hr_topic_label': desk.topic_label(row), 'created_at': row.created_at.isoformat()}
        for row in (_queue().filter(requester=enquiry.requester).exclude(pk=enquiry.pk)[:5]
                    if enquiry.requester_id else [])
    ]
    return data


class HelpDeskView(APIView):
    permission_classes = [IsAuthenticated, IsHRHelpDesk]

    def enquiry(self, pk, *, lock=False):
        queryset = Enquiry.objects.select_for_update(of=('self',)) if lock else _queue()
        return get_object_or_404(queryset, pk=pk, inquiry_type__in=desk.HR_DESK_TYPES)

    def result(self, enquiry):
        return Response({'success': True, 'enquiry': _detail(self.enquiry(enquiry.pk))})


class HelpDeskAccessView(APIView):
    """Menu visibility for people who hold the HR module; the other views enforce the rule."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response({'allowed': desk.can_use_help_desk(request.user)})


class HelpDeskSummaryView(HelpDeskView):
    def get(self, request):
        queues = _views(_queue(), request.user, timezone.now())
        topics = {}
        for kind, service, count in (queues['open'].order_by().values_list('inquiry_type', 'service')
                                     .annotate(Count('id'))):
            topic = str(service or '').removeprefix(desk.TOPIC_PREFIX)
            topic = MANPOWER_TOPIC if kind == desk.MANPOWER_TYPE else (
                topic if topic in desk.TOPIC_LABELS else 'unspecified')
            topics[topic] = topics.get(topic, 0) + count
        return Response({
            'counts': {name: queryset.count() for name, queryset in queues.items()},
            'open_by_topic': topics,
            'topics': [{'value': value, 'label': label} for value, label in desk.HR_TOPICS]
                      + [{'value': MANPOWER_TOPIC, 'label': 'Man Power Request'}],
            'team': [{**_person(user), 'job_title': user.rbac_profile.job_title} for user in desk.hr_team()],
            'transfer_teams': [{'value': value, 'label': label} for value, label in Enquiry.TYPE_CHOICES
                               if value in desk.TRANSFER_TYPES],
        })


class HelpDeskReportView(HelpDeskView):
    """Weekly or monthly figures for the HR team. ?period=week|month&date=any day in it"""

    def get(self, request):
        report = help_desk_report.build_report(
            request.query_params.get('period'), request.query_params.get('date'), user=request.user)
        return Response({**report, 'file_name': help_desk_report.file_name(report, 'pdf').removesuffix('.pdf'),
                         'can_export': desk.can_use_help_desk(request.user, 'export')})


class CanExportHelpDesk(BasePermission):
    message = 'Your HR access does not include exporting. Ask a RADAI administrator for HR export access.'

    def has_permission(self, request, view):
        return desk.can_use_help_desk(request.user, 'export')


class HelpDeskReportFileView(HelpDeskView):
    """The same report as a PDF or Excel file; every download is recorded in the HR audit trail."""
    permission_action = 'export'
    permission_classes = [IsAuthenticated, IsHRHelpDesk, CanExportHelpDesk]
    files = {
        'pdf': (help_desk_report.pdf_file, 'application/pdf'),
        'xlsx': (help_desk_report.excel_file, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
    }

    def get(self, request, extension):
        make, content_type = self.files[extension]
        report = help_desk_report.build_report(
            request.query_params.get('period'), request.query_params.get('date'), user=request.user,
            histories={'week': 12, 'month': 12} if extension == 'xlsx' else None)
        name = help_desk_report.file_name(report, extension)
        response = HttpResponse(make(report), content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{name}"'
        response['Cache-Control'] = 'private, no-store'
        audit(actor=request.user, action='help_desk_report_exported', object_type='help_desk_report',
              object_id=name, request=request)
        return response


class HelpDeskListView(HelpDeskView):
    def get(self, request):
        # Man Power Requests stuck at a stage with no approver get one as soon as HR looks.
        from apps.core.enquiry_workflow import heal_unassigned_requisitions
        heal_unassigned_requisitions(actor=request.user)
        params, now = request.query_params, timezone.now()
        views = _views(_queue(), request.user, now)
        view = params.get('view') or 'open'
        queryset = views.get(view, views['open'])
        if params.get('status'):
            queryset = queryset.filter(status=params['status'])
        if params.get('urgency'):
            queryset = queryset.filter(urgency=params['urgency'])
        topic = params.get('topic')
        if topic == MANPOWER_TOPIC:
            queryset = queryset.filter(inquiry_type=desk.MANPOWER_TYPE)
        elif topic == 'unspecified':
            queryset = queryset.filter(inquiry_type=desk.HR_TYPE).exclude(
                service__in=[desk.service_for_topic(value) for value in desk.TOPIC_LABELS])
        elif topic:
            queryset = queryset.filter(service=f'{desk.TOPIC_PREFIX}{topic}')
        assignee = params.get('assigned_to') or ''
        if assignee == 'me':
            queryset = queryset.filter(assigned_to=request.user)
        elif assignee == 'unassigned':
            queryset = queryset.filter(assigned_to__isnull=True)
        elif assignee:
            queryset = (queryset.filter(assigned_to_id=int(assignee))
                        if re.fullmatch(r'[0-9]{1,18}', assignee) else queryset.none())
        if params.get('overdue') in ('1', 'true'):
            queryset = queryset.filter(due_at__lt=now).exclude(status__in=desk.waiting_or_done())
        search = params.get('search', '').strip()
        if search:
            match = (Q(name__icontains=search) | Q(email__icontains=search)
                     | Q(subject__icontains=search) | Q(message__icontains=search))
            reference = re.fullmatch(r'(?:ENQ-)?([0-9]{1,18})', search, flags=re.IGNORECASE)
            if reference:
                match |= Q(pk=int(reference[1]))
            queryset = queryset.filter(match)
        sort = params.get('sort') or ('due' if view == 'action' else 'newest')
        if sort == 'due':
            queryset = queryset.order_by('due_at', '-created_at')
        elif sort == 'priority':
            queryset = queryset.annotate(rank=Case(
                When(urgency='urgent', then=0), When(urgency='high', then=1), When(urgency='normal', then=2),
                default=3, output_field=IntegerField())).order_by('rank', 'due_at', '-created_at')
        else:
            queryset = queryset.order_by('-created_at', '-pk')
        try:
            page = min(10 ** 6, max(1, int(params.get('page', 1))))
            size = min(100, max(1, int(params.get('page_size', 20))))
        except (TypeError, ValueError):
            page, size = 1, 20
        start = (page - 1) * size
        return Response({'count': queryset.count(), 'page': page, 'page_size': size,
                         'results': [_row(enquiry) for enquiry in queryset[start:start + size]]})


class HelpDeskDetailView(HelpDeskView):
    def get(self, request, pk):
        return self.result(self.enquiry(pk))

    @transaction.atomic
    def patch(self, request, pk):
        enquiry = self.enquiry(pk, lock=True)
        if enquiry.status in ('resolved', 'closed'):
            return Response({'detail': 'This enquiry is closed.'}, status=400)
        data, changes, fields = request.data, {}, {'updated_at'}

        def change(field, value, label=None):
            before = getattr(enquiry, field)
            if before != value:
                changes[label or field] = {'before': before, 'after': value}
                setattr(enquiry, field, value)
                fields.add(field)

        if 'urgency' in data:
            if data['urgency'] not in dict(Enquiry.URGENCY_CHOICES):
                return Response({'detail': 'Choose a valid priority.'}, status=400)
            change('urgency', data['urgency'])
        if desk.is_manpower_request(enquiry) and 'topic' in data:
            return Response({'detail': 'A Man Power Request has no HR topic.'}, status=400)
        if desk.awaiting_approval(enquiry) and ('assigned_to' in data or 'status' in data):
            return Response({'detail': 'This Man Power Request is still in its approval chain. '
                                       'Its approver is set by that chain.'}, status=400)
        if 'topic' in data:
            if data['topic'] not in desk.TOPIC_LABELS:
                return Response({'detail': 'Choose a valid HR topic.'}, status=400)
            change('service', desk.service_for_topic(data['topic']), 'topic')
        if 'assigned_to' in data:
            team = {str(user.pk): user for user in desk.hr_team()}
            assignee = team.get(str(data['assigned_to'])) if data['assigned_to'] else None
            if data['assigned_to'] and assignee is None:
                return Response({'detail': 'HR enquiries can only be assigned to HR Help Desk staff.'}, status=400)
            change('assigned_to_id', assignee.pk if assignee else None, 'assigned_to')
            if 'assigned_to' in changes:
                enquiry.assigned_by, enquiry.assigned_at = request.user, timezone.now() if assignee else None
                fields |= {'assigned_by', 'assigned_at'}
                if 'status' not in data and enquiry.status in ('new', 'assigned'):
                    change('status', 'assigned' if assignee else 'new')
        if 'status' in data and data['status'] != enquiry.status:
            if data['status'] not in EDITABLE_STATUSES:
                return Response({'detail': 'Use Resolve to complete an enquiry.'}, status=400)
            change('status', data['status'])
            if data['status'] == 'in_progress':
                # Work resumes with HR (e.g. after waiting for the employee).
                change('due_at', max(enquiry.due_at or timezone.now(),
                                     timezone.now() + timedelta(hours=desk.HR_SLA_HOURS)))
                changes.pop('due_at', None)
        if not changes:
            return self.result(enquiry)
        enquiry.save(update_fields=sorted(field.removesuffix('_id') for field in fields))
        EnquiryActivity.objects.create(enquiry=enquiry, actor=request.user, action='hr_enquiry_updated',
                                       details=changes)
        if 'assigned_to' in changes and enquiry.assigned_to:
            notify_enquiry_assignment(enquiry, sender=request.user)
        if 'status' in data and 'status' in changes and enquiry.status != 'spam' and enquiry.requester:
            from apps.core.enquiry_workflow import _notify
            _notify(enquiry.requester, sender=request.user, title=f'Request updated: {enquiry.reference}',
                    message=f'Your request status changed to {enquiry.get_status_display()}.',
                    action_url=f'/my-enquiries/{enquiry.pk}', metadata={'enquiry_id': enquiry.pk})
        return self.result(enquiry)


class HelpDeskCommandView(HelpDeskView):
    """POST commands share the lock, completed-state check and error shape."""
    permission_action = 'update'
    blocked_statuses = ('resolved', 'closed', 'spam')

    @transaction.atomic
    def post(self, request, pk):
        enquiry = self.enquiry(pk, lock=True)
        if enquiry.status in self.blocked_statuses:
            return Response({'detail': 'This enquiry is already completed.'}, status=400)
        try:
            return self.command(request, enquiry) or self.result(enquiry)
        except ValueError as exc:
            transaction.set_rollback(True)
            return Response({'detail': str(exc)}, status=400)

    def command(self, request, enquiry):
        raise NotImplementedError


class HelpDeskReplyView(HelpDeskCommandView):
    def command(self, request, enquiry):
        internal = request.data.get('is_internal') in (True, 'true', '1', 1)
        if not internal and enquiry.status == 'pending_confirmation':
            raise ValueError('The employee has been asked to confirm the resolution. Set the status back to '
                             'In progress to continue the conversation.')
        if not internal and not enquiry.assigned_to_id and not desk.awaiting_approval(enquiry) and any(
                user.pk == request.user.pk for user in desk.hr_team()):
            # Answering an unassigned enquiry takes ownership of it.
            enquiry.assigned_to, enquiry.assigned_by, enquiry.assigned_at = request.user, request.user, timezone.now()
            enquiry.save(update_fields=['assigned_to', 'assigned_by', 'assigned_at', 'updated_at'])
        add_response(enquiry, actor=request.user, body=request.data.get('body'), is_internal=internal)


class HelpDeskResolveView(HelpDeskCommandView):
    def command(self, request, enquiry):
        if enquiry.status == 'pending_confirmation':
            raise ValueError('The employee has already been asked to confirm the resolution.')
        propose_resolution(enquiry, actor=request.user, summary=request.data.get('summary'))


class HelpDeskTalentAcquisitionView(HelpDeskCommandView):
    """Move an approved Man Power Request to Talent Acquisition as an open position.

    The position is created once (approval normally creates it already); the request is then
    completed on the HR desk and the requester is told the position is open.
    """
    blocked_statuses = ('spam',)

    def command(self, request, enquiry):
        if not desk.is_manpower_request(enquiry):
            raise ValueError('Only a Man Power Request can be moved to Talent Acquisition.')
        if enquiry.approval_status == 'rejected':
            raise ValueError('This Man Power Request was not approved, so it cannot become an open position.')
        if enquiry.approval_status != 'approved':
            raise ValueError('This Man Power Request is still waiting for approval. It can be moved to '
                             'Talent Acquisition once every approver has approved it.')
        from .requisition_handoff import open_requisition_position
        opening = open_requisition_position(enquiry, actor=request.user)
        if not opening.is_open:
            opening.is_open = True
            opening.save(update_fields=['is_open', 'updated_at'])
        if enquiry.status not in ('resolved', 'closed'):
            now = timezone.now()
            enquiry.status, enquiry.resolved_at = 'resolved', now
            enquiry.resolution_summary = f'Moved to Talent Acquisition as the open position "{opening.title}".'
            enquiry.save(update_fields=['status', 'resolved_at', 'resolution_summary', 'updated_at'])
            EnquiryActivity.objects.create(enquiry=enquiry, actor=request.user, action='moved_to_talent_acquisition',
                                           details={'opening_id': opening.pk})
            if enquiry.requester:
                from apps.core.enquiry_workflow import _notify
                _notify(enquiry.requester, sender=request.user, title=f'Position opened: {enquiry.reference}',
                        message=f'Your man power request "{enquiry.subject}" is now an open position. '
                                'HR is recruiting for it in Talent Acquisition.',
                        action_url=f'/my-enquiries/{enquiry.pk}', metadata={'enquiry_id': enquiry.pk})
        return Response({'success': True, 'opening_id': opening.pk, 'enquiry': _detail(self.enquiry(enquiry.pk))})


class HelpDeskPassView(HelpDeskCommandView):
    def command(self, request, enquiry):
        desk.pass_to_team(enquiry, actor=request.user, inquiry_type=request.data.get('team'),
                          reason=request.data.get('reason'))
        reference, subject, pk = enquiry.reference, enquiry.subject, enquiry.pk
        transaction.on_commit(lambda: self.tell_general_inbox(reference, subject, pk), robust=True)
        return Response({'success': True, 'reference': reference, 'department': enquiry.department})

    @staticmethod
    def tell_general_inbox(reference, subject, pk):
        """Non-HR enquiries always reach the general mailbox, so a passed-on one must too."""
        link = f"{str(getattr(settings, 'FRONTEND_URL', '') or '').rstrip('/')}/admin/enquiries/{pk}"
        EmailMessage(
            subject=f"{ENQUIRY_CONFIG['subject_prefix']} {reference}",
            body=f'{reference} was passed on by Human Resources.\n\nSubject: {subject}\n\nOpen it in RADAI: {link}',
            from_email=ENQUIRY_CONFIG['from_email'], to=[ENQUIRY_CONFIG['recipient_email']],
        ).send(fail_silently=True)
