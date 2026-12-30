"""Joining documents on both candidate forms: what is asked for, and what has arrived.

The CV form takes them early and leaves every one optional; the pre-onboarding form needs an answer for each.
"""
from rest_framework.exceptions import ValidationError

SECTION = 'documents'
MAX_FILES = 5
UAE_QUESTION = 'uae_employer'
_SCAN = '.pdf,.jpg,.jpeg,.png,.webp'


def _document(kind, label, hint='', optional=False, uae_only=False, accept=_SCAN):
    return dict(kind=kind, label=label, hint=hint, optional=optional, uae_only=uae_only, accept=accept)


# "optional" lets the candidate answer "Not applicable to me"; "uae_only" is asked after the UAE employer question.
DOCUMENTS = [
    _document('eid', 'Emirates ID', 'Front and back', optional=True),
    _document('passport', 'Passport', 'Photo page and address page, if your passport has one'),
    _document('degree', 'UAE attested degree certificate', 'Include the attestation stamps'),
    _document('rejlers_cv', 'CV in Rejlers AD format', 'Completed in the Rejlers Abu Dhabi template', accept='.pdf,.docx'),
    _document('labour', 'Labour card and visa cancellation copies', 'From your previous UAE employer', uae_only=True),
    _document('coc', 'COC letter from previous insurer', 'Certificate of Continuity for your health insurance', optional=True),
    _document('resign', 'Resignation acceptance', 'Copy accepted by your current or previous employer', optional=True),
    _document('marksheet', 'Semester mark sheets', 'Clear copies of every semester'),
]
KINDS = {item['kind']: item for item in DOCUMENTS}


def document_rows(data, attachments):
    """One row per document: received, later, provided (with the CV), not_applicable or missing, with its files."""
    from .recruitment_cv import attachment_summary
    # Forms submitted before documents were added have no answers; nothing is assumed about them.
    answers = data.get(SECTION)
    files = {}
    for attachment in attachments:
        files.setdefault(attachment.kind, []).append(attachment)
    rows = []
    for item in DOCUMENTS:
        kind = item['kind']
        received = files.get(kind, [])
        answer = (answers or {}).get(f'{kind}_status', '')
        if received:
            status = 'received'
        elif item['uae_only'] and answers is not None and not answers.get(UAE_QUESTION):
            status = 'not_applicable'
        else:
            status = answer or 'missing'
        rows.append({'kind': kind, 'label': item['label'], 'status': status,
                     'note': (answers or {}).get(f'{kind}_note', '') if status == 'later' else '',
                     'files': [attachment_summary(file) for file in received]})
    return rows


def outstanding(rows):
    return [row for row in rows if row['status'] in ('later', 'missing')]


def require_answers(data, attachments):
    """At submission every document is attached, promised for later, or not applicable."""
    missing = [row['label'] for row in document_rows(data, attachments) if row['status'] == 'missing']
    if missing:
        raise ValidationError({'detail': 'Attach these documents, or choose "I will send it later": ' + ', '.join(missing) + '.'})
