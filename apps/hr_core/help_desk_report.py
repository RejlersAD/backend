"""4.7 HR Help Desk report: what the HR team received and completed, per week or month.

Figures are rebuilt from the append-only enquiry activity log, so a past period keeps the same
figures when an enquiry is reopened or completed later. The files are meant to be handed to
management as proof of work: they carry references, topics and HR colleagues, never the name of
the employee who asked, the subject or the message.
"""
from calendar import monthrange
from datetime import date, datetime, time, timedelta
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.core import hr_help_desk as desk
from apps.core.models import Enquiry

# Weeks and months are calendar periods in the UAE, whatever the server's time zone is.
ZONE = ZoneInfo('Asia/Dubai')
KINDS = ('week', 'month')
HISTORY = {'week': 8, 'month': 6}
OPEN, DONE, PASSED = 'open', 'done', 'passed'
RECEIVED_FROM_TEAM = 'sent_to_hr'
DONE_ACTIONS = ('resolution_proposed', 'resolution_confirmed_and_closed')
OPEN_ACTIONS = ('resolution_rejected', 'requester_replied', 'representative_responded', 'enquiry_escalated')


# ── Periods ─────────────────────────────────────────────────────────────────

class Period:
    """A Monday-to-Sunday week or a calendar month. `end` is exclusive."""

    def __init__(self, kind, day):
        self.kind = kind
        if kind == 'week':
            self.first = day - timedelta(days=day.weekday())
            self.last = self.first + timedelta(days=6)
        else:
            self.first = day.replace(day=1)
            self.last = day.replace(day=monthrange(day.year, day.month)[1])
        self.start = datetime.combine(self.first, time.min, ZONE)
        self.end = datetime.combine(self.last + timedelta(days=1), time.min, ZONE)

    @classmethod
    def parse(cls, kind, value, now):
        """The requested period; anything unreadable or in the future means the current one."""
        today = now.astimezone(ZONE).date()
        try:
            day = date.fromisoformat(str(value or ''))
        except ValueError:
            day = today
        return cls(kind if kind in KINDS else 'week', min(max(day, date(2020, 1, 1)), today))

    def previous(self):
        return Period(self.kind, self.first - timedelta(days=1))

    def back(self, count):
        """This period and the ones before it, oldest first."""
        periods = [self]
        while len(periods) < count:
            periods.append(periods[-1].previous())
        return periods[::-1]

    @property
    def dates(self):
        if self.first.year != self.last.year:
            return f'{_day(self.first)} {self.first.year} – {_day(self.last)} {self.last.year}'
        if self.first.month != self.last.month:
            return f'{_day(self.first)} – {_day(self.last)} {self.last.year}'
        return f'{self.first.day} – {_day(self.last)} {self.last.year}'

    @property
    def label(self):
        if self.kind == 'month':
            return f'{self.first:%B %Y}'
        return f'Week {self.first.isocalendar().week}, {self.dates}'

    @property
    def short(self):
        return f'{self.first:%b %Y}' if self.kind == 'month' else _day(self.first)

    def as_dict(self, now):
        return {'kind': self.kind, 'date': self.first.isoformat(), 'last': self.last.isoformat(),
                'label': self.label, 'short': self.short, 'partial': self.end > now}


def _day(value):
    return f'{value.day} {value:%b}'


# ── One enquiry over time ───────────────────────────────────────────────────

class Ticket:
    """Replays the activity log: when the enquiry was with HR, open, resolved or passed on."""

    def __init__(self, enquiry, activities):
        self.enquiry = enquiry
        self.steps = []    # (time, state, actor_id)
        self.stays = []    # one per arrival at HR: arrived, hours allowed, first answer
        self.replies = []  # (time, actor_id)
        self.confirmed = []
        transfers = [a for a in activities if a['action'] in (RECEIVED_FROM_TEAM, desk.HANDED_OVER)]
        # The first transfer tells where the enquiry started; without one it has always been where it is now.
        started_at_hr = transfers[0]['action'] == desk.HANDED_OVER if transfers else enquiry.inquiry_type == desk.HR_TYPE
        if started_at_hr:
            self._arrive(enquiry.created_at)
        service = enquiry.service
        for activity in activities:
            self._apply(activity)
            if activity['action'] == desk.HANDED_OVER and enquiry.inquiry_type != desk.HR_TYPE:
                service = (activity['details'] or {}).get('from') or ''
        if enquiry.inquiry_type == desk.HR_TYPE:
            self._match_current_status()
        topic = str(service or '').removeprefix(desk.TOPIC_PREFIX)
        self.topic = desk.TOPIC_LABELS.get(topic, 'Not specified')

    @property
    def state(self):
        return self.steps[-1][1] if self.steps else None

    def _arrive(self, moment):
        self.steps.append((moment, OPEN, None))
        self.stays.append({'arrived': moment, 'hours': desk.HR_SLA_HOURS, 'answered': None})

    def _step(self, moment, state, actor=None):
        if state != OPEN:
            self._answered(moment)
        if state != self.state:
            self.steps.append((moment, state, actor))

    def _answered(self, moment):
        if self.stays[-1]['answered'] is None:
            self.stays[-1]['answered'] = moment

    def _apply(self, activity):
        action, moment, actor = activity['action'], activity['created_at'], activity['actor_id']
        details = activity['details'] or {}
        if action == RECEIVED_FROM_TEAM:
            self._arrive(moment)
        elif self.state in (None, PASSED):
            return  # Another team's work is not HR's.
        elif action == desk.HANDED_OVER:
            self._step(moment, PASSED, actor)
        elif action == 'auto_routed':
            self.stays[-1]['hours'] = details.get('sla_hours') or desk.HR_SLA_HOURS
        elif action in DONE_ACTIONS:
            self._step(moment, DONE, actor)
            if action == 'resolution_confirmed_and_closed':
                self.confirmed.append(moment)
        elif action in OPEN_ACTIONS:
            if action == 'representative_responded':
                self.replies.append((moment, actor))
                self._answered(moment)
            self._step(moment, OPEN, actor)
        elif action in ('enquiry_updated', 'hr_enquiry_updated'):
            change = details.get('after') if action == 'enquiry_updated' else details.get('status')
            status = (change or {}).get('status' if action == 'enquiry_updated' else 'after')
            if status:
                self._step(moment, DONE if status in ('resolved', 'closed', 'pending_confirmation') else OPEN, actor)

    def _match_current_status(self):
        """Older enquiries can have a status that never reached the activity log."""
        enquiry = self.enquiry
        done = enquiry.status in ('resolved', 'closed', 'pending_confirmation')
        if not self.steps or done == (self.state == DONE):
            return
        moment = (enquiry.resolution_proposed_at or enquiry.resolved_at or enquiry.closed_at) if done else None
        self._step(max(moment or enquiry.updated_at, self.steps[-1][0]), DONE if done else OPEN, enquiry.assigned_to_id)

    def at(self, moment):
        """(state, since, actor) just before `moment`."""
        found = (None, None, None)
        for since, state, actor in self.steps:
            if since >= moment:
                break
            found = (state, since, actor)
        return found

    def stay(self, moment):
        return next((stay for stay in reversed(self.stays) if stay['arrived'] < moment), None)


def load_tickets():
    from apps.core.models import EnquiryActivity
    moved = EnquiryActivity.objects.filter(action=desk.HANDED_OVER).values('enquiry_id')
    enquiries = list(
        (Enquiry.objects.filter(inquiry_type=desk.HR_TYPE) | Enquiry.objects.filter(pk__in=moved))
        .exclude(status='spam').select_related('feedback').order_by('pk'))
    log = {}
    for activity in EnquiryActivity.objects.filter(
            enquiry_id__in=[enquiry.pk for enquiry in enquiries]).order_by('created_at', 'pk').values(
            'enquiry_id', 'action', 'details', 'created_at', 'actor_id'):
        log.setdefault(activity['enquiry_id'], []).append(activity)
    return [Ticket(enquiry, log.get(enquiry.pk, [])) for enquiry in enquiries]


# ── Figures ─────────────────────────────────────────────────────────────────

def _hours(values):
    return round(sum(value.total_seconds() for value in values) / len(values) / 3600, 1) if values else None


def _within(moment, period):
    return bool(moment) and period.start <= moment < period.end


def measure(tickets, period, now):
    """Figures for one period, and the enquiries behind them.

    open at start + received + reopened - resolved - passed on = open at end
    """
    figures = dict.fromkeys(('opening', 'received', 'reopened', 'resolved', 'passed', 'closing', 'confirmed',
                             'replies', 'replies_due', 'replies_on_time', 'overdue'), 0)
    answer_times, resolve_times, ratings, rows, topics, people = [], [], [], [], {}, {}

    def credit(actor, what):
        person = people.setdefault(actor, {'resolved': 0, 'passed': 0, 'replies': 0})
        person[what] += 1

    for ticket in tickets:
        before = ticket.at(period.start)[0]
        state, since, actor = ticket.at(period.end)
        came = any(_within(stay['arrived'], period) for stay in ticket.stays)
        flags = {
            'opening': before == OPEN, 'received': came and before in (None, PASSED), 'closing': state == OPEN,
            'reopened': before == DONE and state != DONE,
            'resolved': state == DONE and before != DONE,
            'passed': state == PASSED and (before != PASSED or came),
        }
        for name, value in flags.items():
            figures[name] += value
        topic = topics.setdefault(ticket.topic, dict.fromkeys(('received', 'resolved', 'passed', 'open'), 0))
        for name in ('received', 'resolved', 'passed'):
            topic[name] += flags[name]
        topic['open'] += flags['closing']
        for moment, author in ticket.replies:
            if _within(moment, period):
                figures['replies'] += 1
                credit(author, 'replies')
        stay = ticket.stay(period.end)
        answered = stay['answered'] if stay and stay['answered'] and stay['answered'] < period.end else None
        deadline = stay['arrived'] + timedelta(hours=stay['hours']) if stay else None
        if _within(answered, period):
            figures['replies_due'] += 1
            figures['replies_on_time'] += answered <= deadline
            answer_times.append(answered - stay['arrived'])
        late = bool(state == OPEN and answered is None and deadline < min(period.end, now))
        if late:  # Silence past the target counts against it, not only late answers.
            figures['replies_due'] += 1
            figures['overdue'] += 1
        confirmed = any(since <= moment < period.end for moment in ticket.confirmed) if state == DONE else False
        if flags['resolved']:
            figures['confirmed'] += confirmed
            resolve_times.append(since - stay['arrived'])
        if flags['resolved'] or flags['passed']:
            credit(actor, 'resolved' if flags['resolved'] else 'passed')
        feedback = getattr(ticket.enquiry, 'feedback', None)
        if feedback and state == DONE and _within(feedback.created_at, period):
            ratings.append(feedback.rating)
        if any(flags.values()):
            result = {OPEN: 'Open, no reply in time' if late else 'Open',
                      DONE: 'Resolved, confirmed by employee' if confirmed else 'Resolved, employee to confirm',
                      PASSED: 'Passed to another team'}[state]
            rows.append({
                'id': ticket.enquiry.pk if ticket.enquiry.inquiry_type == desk.HR_TYPE else None,
                'reference': ticket.enquiry.reference, 'topic': ticket.topic,
                'priority': ticket.enquiry.get_urgency_display().removesuffix(' Priority'),
                'received': stay['arrived'], 'first_reply': answered,
                'completed': since if state != OPEN else None, 'result': result, 'state': state,
                'late': late or bool(answered and answered > deadline),
                'handled_by': actor if state != OPEN else ticket.enquiry.assigned_to_id,
            })
    figures['handled'] = figures['resolved'] + figures['passed']
    figures.update(
        reply_hours=_hours(answer_times), resolve_hours=_hours(resolve_times), ratings=len(ratings),
        rating=round(sum(ratings) / len(ratings), 1) if ratings else None)
    return {'figures': figures, 'topics': topics, 'people': people, 'rows': rows}


def _history(tickets, period, now, count):
    """Recent periods, without the empty ones from before HR received its first enquiry."""
    first = min((ticket.stays[0]['arrived'] for ticket in tickets if ticket.stays), default=None)
    periods = [item for item in period.back(count) if item is period or first and item.end > first]
    return [{**item.as_dict(now), **measure(tickets, item, now)['figures']} for item in periods]


def build_report(kind, day, *, user, histories=None):
    """The report as plain data. `histories` asks for more trend tables, e.g. {'week': 12, 'month': 12}."""
    from django.contrib.auth import get_user_model
    now = timezone.now()
    period, tickets = Period.parse(kind, day, now), load_tickets()
    current = measure(tickets, period, now)
    actors = {*current['people'], *(row['handled_by'] for row in current['rows'])} - {None}
    names = {person.pk: person.get_full_name() or person.username
             for person in get_user_model().objects.filter(pk__in=actors)}

    def name(actor, empty):
        return names.get(actor, empty)
    order = [label for _, label in desk.HR_TOPICS] + ['Not specified']
    end = min(period.last, now.astimezone(ZONE).date())
    return {
        'period': period.as_dict(now), 'figures': current['figures'],
        'previous': {**period.previous().as_dict(now), **measure(tickets, period.previous(), now)['figures']},
        'next': None if period.end > now else Period(period.kind, period.last + timedelta(days=1)).first.isoformat(),
        'topics': [{'topic': topic, **current['topics'][topic]} for topic in order
                   if any(current['topics'].get(topic, {}).values())],
        'people': sorted(({'name': name(actor, 'Not recorded'), **work} for actor, work in current['people'].items()),
                         key=lambda row: (-row['resolved'] - row['passed'], -row['replies'], row['name'])),
        'history': _history(tickets, period, now, HISTORY[period.kind]),
        'histories': {key: _history(tickets, Period(key, end), now, count) for key, count in (histories or {}).items()},
        'tickets': [{**row, 'handled_by': name(row['handled_by'], '')} for row in current['rows']],
        'reply_target_hours': desk.HR_SLA_HOURS,
        'generated_at': now, 'generated_by': user.get_full_name() or user.username,
    }


# ── Files ───────────────────────────────────────────────────────────────────

PRIVACY_LINE = 'Contains no names of employees who asked, and no subjects or messages.'
DEFINITIONS = (
    'Handled: resolved plus passed to another team. An enquiry counts in the period in which HR completed it.',
    'Resolved: HR gave its solution. The employee then confirms it or reopens the enquiry. If it is reopened and still open when the period ends, it counts as open.',
    'On time: the first HR answer came within the response target. Enquiries still without an answer after the target count as not on time.',
    'Open at start + received + reopened - handled = open at end. Spam is not counted. Times are UAE time; weeks run Monday to Sunday.',
)


def file_name(report, extension):
    period = report['period']
    day = date.fromisoformat(period['date'])
    part = f'{day:%Y-%m}' if period['kind'] == 'month' else f'{day.isocalendar().year}-W{day.isocalendar().week:02d}'
    return f'HR-Help-Desk-Report-{part}.{extension}'


def _percent(figures):
    return f"{round(100 * figures['replies_on_time'] / figures['replies_due'])}%" if figures['replies_due'] else '-'


def duration(hours):
    if hours is None:
        return '-'
    if hours < 1:
        return 'under 1 hour'
    return f'{hours:g} hours' if hours < 48 else f'{round(hours / 24, 1):g} days'


def _local(value):
    return value.astimezone(ZONE).replace(tzinfo=None, second=0, microsecond=0) if value else None


def _stamp(value):
    return f'{_day(_local(value))} {_local(value):%Y, %H:%M}' if value else '-'


def _headline(report):
    f = report['figures']
    return [
        ('Received', f['received']), ('Handled', f['handled']), ('Resolved', f['resolved']),
        ('Passed to another team', f['passed']), ('Open at start', f['opening']), ('Reopened', f['reopened']),
        ('Open at end', f['closing']), ('Open with no reply in time', f['overdue']),
        ('Replies sent to employees', f['replies']),
        ('First replies on time', f"{f['replies_on_time']} of {f['replies_due']} ({_percent(f)})" if f['replies_due'] else '-'),
        ('Average time to first reply', duration(f['reply_hours'])), ('Average time to resolve', duration(f['resolve_hours'])),
        ('Resolved and confirmed by the employee', f"{f['confirmed']} of {f['resolved']}"),
        ('Average employee rating', f"{f['rating']} of 5 ({f['ratings']} ratings)" if f['ratings'] else '-'),
    ]


HISTORY_COLUMNS = (('Open at start', 'opening'), ('Received', 'received'), ('Reopened', 'reopened'), ('Resolved', 'resolved'),
                   ('Passed on', 'passed'), ('Handled', 'handled'), ('Open at end', 'closing'))


def excel_file(report):
    from openpyxl import Workbook
    from openpyxl.chart import BarChart, Reference
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
    book = Workbook()
    head, fill = Font(bold=True, color='FFFFFF'), PatternFill('solid', fgColor='0B2E5C')

    def sheet(title, widths):
        page = book.create_sheet(title)
        for index, width in enumerate(widths, 1):
            page.column_dimensions[get_column_letter(index)].width = width
        page.sheet_view.showGridLines = False
        page.page_setup.orientation, page.page_setup.fitToHeight = 'landscape', 0
        page.sheet_properties.pageSetUpPr.fitToPage = True
        return page

    def add(page, values, header=False):
        page.append(values)
        for cell in page[page.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = 's'  # A name starting with "=" stays text, never a formula.
            elif isinstance(cell.value, datetime):
                cell.number_format = 'dd mmm yyyy hh:mm'
                cell.alignment = Alignment(horizontal='left')
            if header:
                cell.font, cell.fill, cell.alignment = head, fill, Alignment(wrap_text=True, vertical='center')

    book.remove(book.active)
    page = sheet('Summary', (40, 24, 14, 14, 14))
    add(page, ['HR Help Desk report'])
    page['A1'].font = Font(bold=True, size=18, color='0B2E5C')
    add(page, [report['period']['label'] + (' (so far)' if report['period']['partial'] else '')])
    page['A2'].font = Font(bold=True, size=12)
    add(page, [f"Generated {_stamp(report['generated_at'])} by {report['generated_by']}"])
    add(page, [PRIVACY_LINE])
    add(page, [])
    add(page, ['Figure', 'This period'], header=True)
    for label, value in _headline(report):
        add(page, [label, value])
        page.cell(page.max_row, 2).alignment = Alignment(horizontal='left')
    add(page, [])
    add(page, ['Topic', 'Received', 'Resolved', 'Passed on', 'Open at end'], header=True)
    for row in report['topics']:
        add(page, [row['topic'], row['received'], row['resolved'], row['passed'], row['open']])
    add(page, [])
    add(page, ['HR colleague', 'Resolved', 'Passed on', 'Replies sent'], header=True)
    for row in report['people']:
        add(page, [row['name'], row['resolved'], row['passed'], row['replies']])
    add(page, [])
    for line in DEFINITIONS:
        add(page, [line])
        page.cell(page.max_row, 1).font = Font(italic=True, size=9, color='5D7090')

    for kind, title in (('week', 'By week'), ('month', 'By month')):
        rows = report['histories'][kind]
        page = sheet(title, (34, *([13] * 7), 12, 18, 18))
        add(page, [title[3:].title(), *(label for label, _ in HISTORY_COLUMNS), 'On time', 'Average first reply (hours)',
                   'Average to resolve (hours)'], header=True)
        for row in rows:
            add(page, [row['label'] + (' (so far)' if row['partial'] else ''), *(row[key] for _, key in HISTORY_COLUMNS),
                       _percent(row), row['reply_hours'], row['resolve_hours']])
        page.freeze_panes = 'B2'
        chart = BarChart()
        chart.title, chart.height, chart.width, chart.gapWidth, chart.legend.position = f'Received and handled {title.lower()}', 8, 24, 60, 'b'
        for column, colour in ((3, '0057F6'), (7, '0A9B78')):
            chart.add_data(Reference(page, min_col=column, min_row=1, max_row=len(rows) + 1), titles_from_data=True)
            chart.series[-1].graphicalProperties.solidFill = colour
        chart.set_categories(Reference(page, min_col=1, min_row=2, max_row=len(rows) + 1))
        chart.x_axis.delete = chart.y_axis.delete = False
        chart.y_axis.number_format, chart.y_axis.majorUnit = '0', None
        page.add_chart(chart, f'A{len(rows) + 4}')

    page = sheet('Tickets', (14, 28, 11, 20, 20, 20, 15, 34, 26))
    add(page, ['Reference', 'Topic', 'Priority', 'Received by HR', 'First answer', 'Completed', 'Reply on time', 'Result at end of period',
               'Handled by'], header=True)
    for row in report['tickets']:
        add(page, [row['reference'], row['topic'], row['priority'], _local(row['received']), _local(row['first_reply']),
                   _local(row['completed']), on_time(row), row['result'], row['handled_by']])
    page.freeze_panes = 'A2'
    page.auto_filter.ref = page.dimensions
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue()


def on_time(row):
    return 'No' if row['late'] else 'Yes' if row['first_reply'] else 'Not due yet'


def _pdf_fonts():
    """DejaVu prints every European name; the built-in font is the fallback."""
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    folder = Path('/usr/share/fonts/truetype/dejavu')
    try:
        for name, file in (('HDSans', 'DejaVuSans.ttf'), ('HDSans-Bold', 'DejaVuSans-Bold.ttf')):
            if name not in pdfmetrics.getRegisteredFontNames():
                pdfmetrics.registerFont(TTFont(name, str(folder / file)))
        return 'HDSans', 'HDSans-Bold'
    except Exception:
        return 'Helvetica', 'Helvetica-Bold'


def pdf_file(report):
    from xml.sax.saxutils import escape

    from django.conf import settings
    from reportlab.graphics.charts.barcharts import VerticalBarChart
    from reportlab.graphics.charts.legends import Legend
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import CondPageBreak, Image, KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
    regular, bold = _pdf_fonts()
    ink, muted, line, soft = (colors.HexColor(value) for value in ('#081735', '#5d7090', '#d4dfef', '#f3f7fd'))
    blue, green = colors.HexColor('#0057f6'), colors.HexColor('#0a9b78')
    body = ParagraphStyle('body', fontName=regular, fontSize=8, leading=10.5, textColor=ink)
    small = ParagraphStyle('small', parent=body, fontSize=7, leading=9.5, textColor=muted)
    strong = ParagraphStyle('strong', parent=body, fontName=bold)
    header = ParagraphStyle('header', parent=strong, textColor=colors.white, fontSize=7, leading=9, splitLongWords=0)
    title = ParagraphStyle('title', parent=strong, fontSize=19, leading=23)
    section = ParagraphStyle('section', parent=strong, fontSize=11.5, leading=15, spaceBefore=11, spaceAfter=5)
    number = ParagraphStyle('number', parent=strong, fontSize=17, leading=21)
    compact = ParagraphStyle('compact', parent=body, fontSize=7, leading=9.5)
    width = A4[0] - 32 * mm - 12  # the page frame keeps 6 points on each side

    def text(value, style=body):
        return Paragraph(escape(str(value)), style)

    def grid(columns, rows, widths, style=body):
        table = Table([[text(column, header) for column in columns], *([text(value, style) for value in row] for row in rows)],
                      colWidths=[width * part / sum(widths) for part in widths], repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#0b2e5c')), ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, soft]), ('LINEBELOW', (0, 1), (-1, -1), .4, line),
            ('TOPPADDING', (0, 0), (-1, -1), 3), ('BOTTOMPADDING', (0, 0), (-1, -1), 4), ('LEFTPADDING', (0, 0), (-1, -1), 5), ('RIGHTPADDING', (0, 0), (-1, -1), 3)]))
        return table

    f, period = report['figures'], report['period']
    story = []
    heading = [text('HR Help Desk report', title),
               text(period['label'] + (' (so far)' if period['partial'] else ''), ParagraphStyle('p', parent=strong, fontSize=11, leading=15)),
               text(f"Generated {_stamp(report['generated_at'])} (UAE) by {report['generated_by']}. {PRIVACY_LINE}", small)]
    logo = Path(settings.BASE_DIR) / 'apps/procurement/assets/rejlers-pr-po-logo.png'
    if logo.exists():
        picture = Image(str(logo))
        picture._restrictSize(36 * mm, 12 * mm)
        story.append(Table([[heading, picture]], colWidths=[width - 40 * mm, 40 * mm], style=[
            ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('ALIGN', (1, 0), (1, 0), 'RIGHT'), ('LEFTPADDING', (0, 0), (-1, -1), 0)]))
    else:
        story += heading
    story.append(Spacer(1, 5 * mm))
    tiles = [('Received', f['received'], ''), ('Handled', f['handled'], f"{f['resolved']} resolved, {f['passed']} passed on"),
             ('First replies on time', _percent(f), f"{f['replies_on_time']} of {f['replies_due']}, target {report['reply_target_hours']} hours"),
             ('Open at end', f['closing'], f"{f['overdue']} with no reply in time")]
    story.append(Table([[[text(label, small), text(value, number), text(note, small)] for label, value, note in tiles]],
                       colWidths=[width / 4] * 4, style=[
                           ('BOX', (0, 0), (-1, -1), .6, line), ('INNERGRID', (0, 0), (-1, -1), .6, line),
                           ('BACKGROUND', (0, 0), (-1, -1), soft), ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('BOTTOMPADDING', (0, 0), (-1, -1), 7)]))
    story.append(Spacer(1, 3 * mm))
    story.append(text(
        f"{f['opening']} open at start + {f['received']} received + {f['reopened']} reopened - {f['handled']} handled = {f['closing']} open at end. "
        f"Average time to first reply: {duration(f['reply_hours'])}. Average time to resolve: {duration(f['resolve_hours'])}. "
        f"Replies sent: {f['replies']}. Confirmed by the employee: {f['confirmed']} of {f['resolved']}."
        + (f" Average rating: {f['rating']} of 5 ({f['ratings']} ratings)." if f['ratings'] else '')))

    history = report['history']
    drawing = Drawing(width, 46 * mm)
    chart = VerticalBarChart()
    chart.x, chart.y, chart.width, chart.height = 22, 18, width - 30, 32 * mm
    chart.data = [[row['received'] for row in history], [row['handled'] for row in history]]
    chart.categoryAxis.categoryNames = [row['short'] for row in history]
    for axis in (chart.categoryAxis, chart.valueAxis):
        axis.labels.fontName, axis.labels.fontSize, axis.labels.fillColor, axis.strokeColor = regular, 7, muted, line
    top = max(max(series) for series in chart.data)
    chart.valueAxis.valueMin, chart.valueAxis.valueStep = 0, max(1, -(-top // 4))
    chart.valueAxis.valueMax = max(1, -(-top // chart.valueAxis.valueStep)) * chart.valueAxis.valueStep
    chart.valueAxis.labelTextFormat = '%d'
    chart.valueAxis.visibleGrid, chart.valueAxis.gridStrokeColor, chart.valueAxis.gridStrokeWidth = 1, colors.HexColor('#e8eef7'), .5
    chart.groupSpacing, chart.barSpacing = 14, 1.5
    for index, colour in enumerate((blue, green)):
        chart.bars[index].fillColor, chart.bars[index].strokeColor = colour, None
    legend = Legend()
    legend.x, legend.y, legend.alignment, legend.columnMaximum = width - 110, 45 * mm, 'right', 1
    legend.fontName, legend.fontSize, legend.fillColor, legend.deltax, legend.dxTextSpace = regular, 7, muted, 55, 4
    legend.dx = legend.dy = 6
    legend.strokeWidth = 0
    legend.colorNamePairs = [(blue, 'Received'), (green, 'Handled')]
    drawing.add(chart)
    drawing.add(legend)
    story.append(KeepTogether([text('By week' if period['kind'] == 'week' else 'By month', section), drawing]))
    story.append(grid(['Period', *(label for label, _ in HISTORY_COLUMNS), 'On time'],
                      [[row['label'] + (' (so far)' if row['partial'] else ''), *(row[key] for _, key in HISTORY_COLUMNS), _percent(row)]
                       for row in history], [3.3, 1, 1.25, 1.35, 1.25, 1, 1.2, 1, 1]))
    if report['topics']:
        story.append(KeepTogether([text('By topic', section), grid(
            ['Topic', 'Received', 'Resolved', 'Passed on', 'Open at end'],
            [[row['topic'], row['received'], row['resolved'], row['passed'], row['open']] for row in report['topics']], [4, 1, 1, 1, 1])]))
    if report['people']:
        story.append(KeepTogether([text('By HR colleague', section), grid(
            ['HR colleague', 'Resolved', 'Passed on', 'Replies sent'],
            [[row['name'], row['resolved'], row['passed'], row['replies']] for row in report['people']], [4, 1, 1, 1])]))
    def day(value):
        return _stamp(value).replace(' ', '\u00a0').replace(',\u00a0', ', ')

    story.append(CondPageBreak(45 * mm))
    story.append(text('Enquiries behind these figures', section))
    story.append(grid(['Reference', 'Topic', 'Received by HR', 'First answer', 'Completed', 'On time', 'Result', 'Handled by'], [
        [row['reference'], row['topic'], day(row['received']), day(row['first_reply']), day(row['completed']), on_time(row),
         row['result'], row['handled_by'] or '-'] for row in report['tickets']], [1.6, 1.8, 1.6, 1.6, 1.6, 1.1, 2, 2], compact)
        if report['tickets'] else text('No HR enquiries were open, received or completed in this period.'))
    story.append(KeepTogether([text('How the figures are counted', section), *(text(line_, small) for line_ in DEFINITIONS)]))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont(regular, 7)
        canvas.setFillColor(muted)
        canvas.drawString(16 * mm, 9 * mm, f"HR Help Desk report, {period['label']}")
        canvas.drawRightString(A4[0] - 16 * mm, 9 * mm, f'Page {document.page}')
        canvas.restoreState()

    stream = BytesIO()
    SimpleDocTemplate(stream, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=14 * mm, bottomMargin=16 * mm,
                      title=f"HR Help Desk report, {period['label']}", author='RADAI').build(story, onFirstPage=footer, onLaterPages=footer)
    return stream.getvalue()
