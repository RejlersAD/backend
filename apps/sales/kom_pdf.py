"""Minutes of the internal bid kick-off meeting as a PDF (WeasyPrint, company letterhead style)."""
from zoneinfo import ZoneInfo

from django.conf import settings
from django.template.loader import render_to_string

from .kom_agenda import NOT_FOUND
from .letter_defaults import get_letterhead_defaults, get_logo_path

TEMPLATE = 'sales/kom/minutes.html'
ZONE = ZoneInfo('Asia/Dubai')


def _when(value, pattern):
    return value.astimezone(ZONE).strftime(pattern) if value else ''


def minutes_context(row, deal, *, approver, approved_at):
    from .kom import CATEGORIES, _person
    from .kom_registers import COMPLIANCE

    titles = {item['key']: item['title'] for item in row.agenda}
    logo = get_logo_path()
    requirements = ((row.registers or {}).get('requirements') or {}).get('items') or []
    compliance = row.compliance or {}
    tally = {}
    for entry in requirements:
        status = (compliance.get(entry['id']) or {}).get('status', 'open')
        tally[status] = tally.get(status, 0) + 1
    return {
        'letterhead': get_letterhead_defaults(), 'logo_uri': logo.as_uri() if logo else '',
        'deal': deal, 'client': deal.client.company_name if deal.client_id else '',
        'revision': row.revision, 'meeting_at': _when(row.meeting_at, '%d %b %Y, %H:%M'),
        'location': row.location, 'attendees': row.attendees,
        # Only the items the meeting covered; an item left out as not applicable is not minuted.
        'agenda': [{**item, 'empty': item.get('empty_note') if item.get('kind') == 'tender' else ''}
                   for item in row.agenda if item.get('included', True)],
        'not_found': NOT_FOUND,
        'decisions': [{**item, 'category_label': CATEGORIES.get(item.get('category'), ''),
                       'agenda_title': titles.get(item.get('agenda_key'), '')} for item in row.decisions],
        'actions': [{**item, 'agenda_title': titles.get(item.get('agenda_key'), '')} for item in row.actions or []],
        'clarifications': [item for item in row.clarifications or [] if item.get('include', True)],
        'compliance': [{'label': COMPLIANCE[key], 'count': tally[key]} for key in COMPLIANCE if key in tally],
        'compliance_items': [{**entry, 'compliance': COMPLIANCE[(compliance.get(entry['id']) or {}).get('status', 'open')],
                              'note': (compliance.get(entry['id']) or {}).get('note', '')}
                             for entry in requirements if entry['id'] in compliance],
        'approved_by': _person(approver), 'approved_at': _when(approved_at, '%d %b %Y'),
        'prepared_by': _person(row.created_by),
    }


def render_minutes(row, deal, *, approver, approved_at):
    """PDF bytes of the minutes. Raises RuntimeError when WeasyPrint is unavailable."""
    try:
        from weasyprint import HTML
    except ImportError:
        raise RuntimeError('PDF generation requires weasyprint.') from None
    html = render_to_string(TEMPLATE, minutes_context(row, deal, approver=approver, approved_at=approved_at))
    logo = get_logo_path()
    base_url = logo.parent.as_uri() if logo else str(settings.BASE_DIR)
    return HTML(string=html, base_url=base_url).write_pdf()
