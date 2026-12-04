"""Readers for tender documents: one per format, one entry point.

`read_document` returns an `Ingested` result: located text chunks, one coverage diagnostic
(empty when the file was read completely) and metadata such as the email chain. A
diagnostic marks the source "partial"; intentional omissions (helper sheets, running
headers, signatures) are recorded in metadata, not as incompleteness.
"""
from dataclasses import dataclass, field
from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import PurePosixPath

from .email_chain import split_chain
from .text import clean, normalise, split_chunks

SOURCE_BYTES = 32 * 1024 * 1024
CHUNK_CHARS = 12_000
MAX_TEXT = 2_000_000
MAX_NESTING = 2
LOCATION = 110  # Chunk.location holds 120 characters including ", part N"

# Most serious first: the one kept when several apply.
_SEVERITY = ('source_too_large', 'invalid_document', 'unsupported_format', 'no_readable_text', 'text_limit',
             'msg_body_unavailable', 'some_pages_have_no_text', 'attachment_not_read', 'attachment_too_large',
             'attachment_limit', 'attachment_depth_limit', 'embedded_objects_not_read', 'spreadsheet_structure_budget')


@dataclass
class Ingested:
    pieces: list = field(default_factory=list)   # [(location, text)] before chunking
    diagnostic: str = ''
    meta: dict = field(default_factory=dict)

    def chunks(self):
        result = []
        for location, text in self.pieces:
            result.extend(split_chunks(location[:LOCATION], text, CHUNK_CHARS))
        return result


def worst(*codes):
    codes = [code for code in codes if code]
    if not codes:
        return ''
    return min(codes, key=lambda code: _SEVERITY.index(code) if code in _SEVERITY else len(_SEVERITY))


def read_document(stream, name, size, depth=0):
    """Read one file (any supported format) into an `Ingested` result."""
    if size > SOURCE_BYTES:
        return Ingested(diagnostic='source_too_large')
    suffix = PurePosixPath(str(name or '').lower()).suffix
    data = stream.read(SOURCE_BYTES + 1)
    if len(data) > SOURCE_BYTES:
        return Ingested(diagnostic='source_too_large')
    try:
        if suffix == '.pdf':
            from .pdf import read_pdf
            pieces, diagnostic = read_pdf(data)
            result = _email_printout(pieces, diagnostic) or Ingested(pieces, diagnostic)
        elif suffix == '.zip':
            result = _zip(data, depth)
        elif suffix in {'.xlsx', '.xlsm', '.xls'}:
            result = _spreadsheet(data, suffix)
        elif suffix == '.docx':
            result = _docx(data)
        elif suffix == '.msg':
            result = _msg(data, depth)
        elif suffix == '.eml':
            result = _eml(data, depth)
        else:
            from ...analysis_content import extract_analysis_chunks
            chunks, diagnostic = extract_analysis_chunks(BytesIO(data), name, len(data))
            # Already chunked by the shared reader: keep its locations without the part suffix.
            result = Ingested([(location.rsplit(', part ', 1)[0], text) for location, text in chunks], diagnostic)
    except Exception:  # corrupt or hostile files are a coverage result, never a crash
        return Ingested(diagnostic='invalid_document')
    total, kept = 0, []
    for location, text in result.pieces:
        text = text[:max(0, MAX_TEXT - total)]
        if text.strip():
            kept.append((location, text))
            total += len(text)
        if total >= MAX_TEXT:
            result.diagnostic = worst(result.diagnostic, 'text_limit')
            break
    result.pieces = kept
    if not kept and not result.diagnostic:
        result.diagnostic = 'no_readable_text'
    return result


def _email_printout(pieces, diagnostic):
    """An email saved as PDF: split its chain like a mail file (headers become metadata)."""
    import re

    page_text = [(location, text) for location, text in pieces if ', table ' not in location]
    if not page_text:
        return None
    opening = page_text[0][1].split('\n')[:12]
    labels = {match.group(1).casefold() for line in opening
              for match in [re.match(r'^\s*(From|Sent|Date|To|Subject)\s*:', line, re.I)] if match}
    if 'from' not in labels or not ({'sent', 'date'} & labels) or not ({'to', 'subject'} & labels):
        return None
    chain = split_chain('\n'.join(text for _, text in page_text))
    chain_pieces, chain_meta = _chain_pieces(chain)
    tables = [(location, text) for location, text in pieces if ', table ' in location]
    return Ingested(chain_pieces + tables, diagnostic, {'messages': chain_meta, 'email_printout': True})


_ZIP_MEMBERS = 200
_ZIP_TOTAL = 128 * 1024 * 1024
_ZIP_RATIO = 200


def _zip(data, depth):
    """Read the documents in a zip archive (bounded: count, size, compression ratio, nesting)."""
    import zipfile

    if depth + 1 > MAX_NESTING:
        return Ingested(diagnostic='attachment_depth_limit')
    archive = zipfile.ZipFile(BytesIO(data))
    pieces, files, diagnostic, total = [], [], '', 0
    members = [item for item in archive.infolist() if not item.is_dir()]
    if len(members) > _ZIP_MEMBERS:
        members, diagnostic = members[:_ZIP_MEMBERS], 'attachment_limit'
    for item in members:
        path = PurePosixPath(item.filename.replace('\\', '/'))
        if path.is_absolute() or '..' in path.parts or path.name.startswith(('.', '~$')) or '__MACOSX' in path.parts:
            continue  # unsafe paths and system files are never read
        too_large = (item.file_size > SOURCE_BYTES or total + item.file_size > _ZIP_TOTAL
                     or (item.compress_size and item.file_size / item.compress_size > _ZIP_RATIO))
        if too_large:
            files.append({'name': str(path)[:200], 'diagnostic': 'attachment_too_large'})
            diagnostic = worst(diagnostic, 'attachment_too_large')
            continue
        with archive.open(item) as member:
            content = member.read(SOURCE_BYTES + 1)
        total += len(content)
        inner = _read_attachment(path.name, content, depth)
        pieces.extend(_attachment_pieces(str(path), inner))
        files.append({'name': str(path)[:200], 'diagnostic': inner.diagnostic})
        diagnostic = _attachment_diagnostic(diagnostic, inner.diagnostic)
    return Ingested(pieces, diagnostic, {'attachments': files})


def _spreadsheet(data, suffix):
    from .spreadsheet import read_xls, read_xlsx, workbook_text

    book = read_xls(data) if suffix == '.xls' else read_xlsx(BytesIO(data), len(data))
    pieces, skipped = workbook_text(book)
    meta = {'skipped_sheets': skipped} if skipped else {}
    diagnostic = book.diagnostic
    if diagnostic == 'spreadsheet_structure_not_checked':
        meta['structure_checked'] = False  # large workbook read in streaming mode
        diagnostic = ''
    return Ingested(pieces, diagnostic, meta)


def _docx(data):
    from docx import Document
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    from .spreadsheet import Sheet, render_sheet

    def cell_text(cell):
        paragraphs = (''.join(node.text or '' for node in paragraph.iter(qn('w:t')))
                      for paragraph in cell.iter(qn('w:p')))
        return ' '.join(' '.join(paragraphs).split())

    document = Document(BytesIO(data))
    lines, tables = [], 0
    for child in document.element.body.iterchildren():
        tag = child.tag.rsplit('}', 1)[-1]
        if tag == 'p':
            text = Paragraph(child, document).text.strip()
            if text:
                lines.append(text)
        elif tag == 'tbl':
            # Cells read from the XML: python-docx's row.cells rebuilds the grid per row (slow on
            # large tables). A merged cell appears once; continuation cells are empty.
            rows = [[cell_text(cell) for cell in row.iterchildren(qn('w:tc'))]
                    for row in child.iterchildren(qn('w:tr'))]
            rendered = render_sheet(Sheet(name='', rows=rows))
            if rendered.strip():
                tables += 1
                lines.append(rendered)
    # Headers and footers repeat on every page and are intentionally not read.
    embedded = any('oleObject' in rel.reltype or rel.reltype.endswith('/package')
                   for rel in document.part.rels.values())
    return Ingested([('Document text', normalise('\n'.join(lines)))],
                    'embedded_objects_not_read' if embedded else '', {'tables': tables})


def _chain_pieces(messages):
    """Pieces and metadata for an email thread: one piece per message."""
    pieces, meta = [], []
    count = len(messages)
    for index, message in enumerate(messages, 1):
        location = f'Message {index} of {count}'
        meta.append(message.summary(index, location))
        if message.body.strip():
            pieces.append((location, message.body))
    return pieces, meta


_IMAGES = {'.png', '.jpg', '.jpeg', '.gif', '.bmp', '.tif', '.tiff', '.emf', '.wmf'}
_DECORATION_BYTES = 300 * 1024


def _read_attachment(name, content, depth):
    """Read one attachment; small images (logos, signature graphics) are decoration, not content."""
    if PurePosixPath(name.lower()).suffix in _IMAGES and len(content) <= _DECORATION_BYTES:
        return Ingested(diagnostic='image_skipped')
    if depth + 1 > MAX_NESTING:
        return Ingested(diagnostic='attachment_depth_limit')
    return read_document(BytesIO(content), name, len(content), depth + 1)


def _attachment_diagnostic(diagnostic, inner):
    if not inner or inner == 'image_skipped':
        return diagnostic
    return worst(diagnostic, 'attachment_not_read' if inner in {
        'unsupported_format', 'invalid_document', 'no_readable_text'} else inner)


def _attachment_pieces(name, ingested):
    """Prefix located pieces with a short attachment name, keeping the inner page or sheet visible."""
    label = PurePosixPath(name).name or 'attachment'
    label = label if len(label) <= 36 else f'{label[:33]}…'
    return [(f'Attachment {label} › {location.removeprefix("Attachment ")}'[:LOCATION], text)
            for location, text in ingested.pieces]


def _msg(data, depth):
    from .msg import read_msg

    def read_attachment(name, content):
        inner = _read_attachment(name, content, depth)
        return inner.pieces, inner.diagnostic

    messages, attachments, diagnostic = read_msg(data, read_attachment, depth)
    headers, body = messages[0]
    chain = split_chain(body, top_headers=headers)
    pieces, chain_meta = _chain_pieces(chain)
    files = []
    for name, inner_pieces, inner_diagnostic in attachments:
        if inner_pieces and inner_pieces[0][0] == 'message':
            inner_headers, inner_body = inner_pieces[0][1][0]
            inner_chain = split_chain(inner_body, top_headers=inner_headers)
            inner, _ = _chain_pieces(inner_chain)
            pieces.extend(_attachment_pieces(name, Ingested(inner)))
        else:
            pieces.extend(_attachment_pieces(name, Ingested(inner_pieces)))
        files.append({'name': name[:200], 'diagnostic': inner_diagnostic})
        diagnostic = _attachment_diagnostic(diagnostic, inner_diagnostic)
    return Ingested(pieces, diagnostic, {'messages': chain_meta, 'attachments': files})


def _eml(data, depth):
    from ...analysis_content import _plain

    message = BytesParser(policy=policy.default).parsebytes(data)
    part = message.get_body(preferencelist=('plain', 'html'))
    body = str(part.get_content()) if part else ''
    if part and part.get_content_type() == 'text/html':
        body = _plain(body)
    headers = {key: ' '.join(str(message[label]).split())[:2000]
               for key, label in (('from', 'From'), ('sent', 'Date'), ('to', 'To'), ('cc', 'Cc'), ('subject', 'Subject'))
               if message[label]}
    chain = split_chain(body, top_headers=headers)
    pieces, chain_meta = _chain_pieces(chain)
    files, diagnostic = [], ''
    for attachment in message.iter_attachments():
        name = attachment.get_filename() or 'attachment'
        content = attachment.get_payload(decode=True) or b''
        inner = _read_attachment(name, content, depth)
        pieces.extend(_attachment_pieces(name, inner))
        files.append({'name': name[:200], 'diagnostic': inner.diagnostic})
        diagnostic = _attachment_diagnostic(diagnostic, inner.diagnostic)
    return Ingested(pieces, diagnostic, {'messages': chain_meta, 'attachments': files})


__all__ = ['Ingested', 'read_document', 'clean']
