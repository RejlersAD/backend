"""Private media URLs for local (non-S3) storage — V-05.

S3 storage keeps every object private and hands out short-lived presigned
URLs only from record-scoped APIs. Local storage had no equivalent: anything
under MEDIA_ROOT was served to anyone who knew the path. This module gives
local storage the same contract for sensitive document stores:

* ``SignedFileSystemStorage.url()`` appends an expiring HMAC signature
  (keyed by SECRET_KEY) for private prefixes, so every serializer that already
  emits ``file.url`` keeps working unchanged (links, iframes, <img>);
* the public media route serves a private prefix only with a valid,
  unexpired signature for that exact path.

Lifetimes match the S3 configuration: documents 1 hour
(AWS_QUERYSTRING_EXPIRE), photos 7 days (EmployeeMaster.refresh_photo_url).
"""
import posixpath
import time
from urllib.parse import urlencode

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.crypto import constant_time_compare, salted_hmac

SIGNATURE_SALT = 'radai.private-media.v1'
# Expiry is rounded up to this window so a URL stays stable (cacheable) for a while.
EXPIRY_WINDOW_SECONDS = 600

PHOTO_PREFIXES = ('employee_photos/', 'profile_photos/', 'avatars/')
DOCUMENT_PREFIXES = (
    'profile_documents/',     # rbac ProfileDocument (also /rbac/profile-documents/<id>/content/)
    'leave_attachments/',     # payroll LeaveRequest.attachment
    'crs_documents/',         # crs_documents CRSDocument / versions
    'crs/',                   # crs CRS PDFs
    'site_visits/',           # site_visits check-in / check-out photos
    'invoice_tracker/',       # invoice_tracker InvoiceAttachment
    'invoices/',              # finance incoming invoices
    'invoice_ocr_queue/',     # finance staged invoice PDFs
    'enquiry_attachments/',   # core EnquiryAttachment
    'procurement/',           # procurement requisition / order / signed documents
    'proposal-word/',         # sales proposal Word outputs
)


def _project_control_prefix():
    try:
        from apps.project_control.config import S3_BASE_PREFIX
        return f'{S3_BASE_PREFIX.strip("/")}/'
    except Exception:
        return 'project-control/'


def document_ttl():
    return int(getattr(settings, 'PRIVATE_MEDIA_URL_TTL', 3600))


def photo_ttl():
    return int(getattr(settings, 'PRIVATE_MEDIA_PHOTO_URL_TTL', 604800))


def normalize(name):
    """Canonical relative path; '..' and duplicate separators cannot dodge matching."""
    cleaned = posixpath.normpath(str(name or '').replace('\\', '/')).lstrip('/')
    return '' if cleaned in ('.', '') else cleaned


def _ttl_for(name):
    lowered = normalize(name).lower()
    if lowered.startswith(PHOTO_PREFIXES):
        return photo_ttl()
    if lowered.startswith(DOCUMENT_PREFIXES + (_project_control_prefix().lower(),)):
        return document_ttl()
    return None


def is_private(name):
    return _ttl_for(name) is not None


def _signature(name, expires):
    return salted_hmac(SIGNATURE_SALT, f'{normalize(name)}\n{expires}').hexdigest()


def signed_query(name, now=None):
    ttl = _ttl_for(name)
    now = int(time.time() if now is None else now)
    expires = (now // EXPIRY_WINDOW_SECONDS + 1) * EXPIRY_WINDOW_SECONDS + ttl
    return urlencode({'exp': expires, 'sig': _signature(name, expires)})


def signature_valid(name, expires, signature, now=None):
    ttl = _ttl_for(name)
    if ttl is None:
        return True
    try:
        expires = int(expires)
    except (TypeError, ValueError):
        return False
    now = int(time.time() if now is None else now)
    if expires <= now or expires > now + ttl + EXPIRY_WINDOW_SECONDS:
        return False
    return bool(signature) and constant_time_compare(str(signature), _signature(name, expires))


class SignedFileSystemStorage(FileSystemStorage):
    """Local default storage whose private-prefix URLs carry an expiring signature."""

    def url(self, name):
        url = super().url(name)
        if name and is_private(name):
            url = f'{url}{"&" if "?" in url else "?"}{signed_query(name)}'
        return url
