"""Deterministic, project-scoped excerpts from existing controlled file stores."""
import csv
import hashlib
import io
import itertools
import re
import zipfile
from pathlib import Path

from rest_framework.exceptions import ValidationError


MAX_BYTES = 32 * 1024 * 1024  # the size Claude itself accepts for one file
MAX_PAGES = 1000         # PDF pages, Excel sheets or slides read from one file
MAX_PAGE_CHARS = 4000    # one extracted part; longer text is split into several parts, not cut off
MAX_PARTS = 2000         # parts kept per file (about 8 million characters)
MAX_SHEET_ROWS = 50000
OFFICE = ('.docx', '.xlsx', '.xlsm', '.pptx')  # zip-based Office files
ALLOWED = {'.pdf', '.csv', '.txt', *OFFICE}
# Formats people still try, with what to do instead.
LEGACY_HINTS = {
    '.xls': 'Old Excel format (.xls). In Excel choose File > Save As > Excel Workbook (.xlsx), then attach that file.',
    '.xlsb': 'Binary Excel format (.xlsb). In Excel choose File > Save As > Excel Workbook (.xlsx), then attach that file.',
    '.doc': 'Old Word format (.doc). In Word choose File > Save As > Word Document (.docx), then attach that file.',
    '.docm': 'Word file with macros (.docm). In Word choose File > Save As > Word Document (.docx), then attach that file.',
    '.ppt': 'Old PowerPoint format (.ppt). In PowerPoint choose File > Save As > PowerPoint Presentation (.pptx), then attach that file.',
}


def split_parts(lines, location, repeat=''):
    """Whole lines grouped into parts of at most MAX_PAGE_CHARS. `repeat` (a sheet's header row) opens every later part."""
    parts, current, size = [], [], 0
    for line in lines:
        while line:
            room = MAX_PAGE_CHARS - size - 1
            if len(line) > room and current and size > len(repeat) + 1:
                parts.append('\n'.join(current))
                current = [repeat] if repeat else []
                size = len(repeat) + 1 if repeat else 0
                continue
            piece, line = line[:room], line[room:]
            current.append(piece)
            size += len(piece) + 1
    if current:
        parts.append('\n'.join(current))
    parts = [part for part in parts if part.strip()]
    if len(parts) == 1:
        return [{'location': location, 'text': parts[0]}]
    return [{'location': f'{location} (part {n} of {len(parts)})', 'text': part} for n, part in enumerate(parts, start=1)]


def _cell(value):
    if value is None:
        return ''
    if isinstance(value, float):
        return f'{value:.10g}'
    return re.sub(r'\s+', ' ', str(value)).removesuffix(' 00:00:00').strip()


def _row(cells):
    """Cells joined in place: blanks between values stay, so a value never moves under another column's heading."""
    while cells and not cells[-1]:
        cells.pop()
    return ' | '.join(cells)


def _word_lines(document):
    """Paragraphs and tables of a Word document in reading order, with the page header first."""
    from docx.table import Table

    def table_lines(table):
        for row in table.rows:
            cells, seen = [], None
            for cell in row.cells:
                if cell._tc is seen:  # a merged cell is reported once per column it spans
                    continue
                seen = cell._tc
                cells.append(_cell(cell.text))
            line = _row(cells)
            if line:
                yield line

    def lines(container):
        for block in container.iter_inner_content():
            if isinstance(block, Table):
                yield from table_lines(block)
            elif block.text.strip():
                style = (getattr(block.style, 'name', '') or '') if block.style is not None else ''
                yield ('# ' if style.startswith(('Heading', 'Title')) else '') + block.text.strip()

    header = list(dict.fromkeys(line for section in document.sections[:3] if not section.header.is_linked_to_previous
                                for line in lines(section.header)))
    if header:
        yield 'Page header: ' + ' / '.join(header)
    yield from lines(document)


def _excel_pages(raw):
    """([part], truncated): every sheet with its row numbers. A formula Excel has not calculated yet is given as text."""
    from openpyxl import load_workbook
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        uncalculated = any(re.search(rb'</f>\s*(?:<v\s*/>|<v></v>|</c>)', archive.read(name)) for name in archive.namelist()
                           if name.startswith('xl/worksheets/') and name.endswith('.xml'))
    book = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    formulas = load_workbook(io.BytesIO(raw), read_only=True) if uncalculated else None
    pages, truncated = [], len(book.worksheets) > MAX_PAGES
    try:
        for index, sheet in enumerate(book.worksheets[:MAX_PAGES]):
            rows = sheet.iter_rows(max_row=MAX_SHEET_ROWS, values_only=True)
            other = (formulas.worksheets[index].iter_rows(max_row=MAX_SHEET_ROWS, values_only=True) if formulas
                     else itertools.repeat(()))
            lines, header = [], ''
            for number, (row, source) in enumerate(zip(rows, other), start=1):
                cells = [_cell(value if value not in (None, '') or position >= len(source) else source[position])
                         for position, value in enumerate(row)]
                text = _row(cells)
                if text:
                    lines.append(f'{number}: {text}')
                    if not header and sum(bool(cell) for cell in cells) > 1:
                        header = lines[-1][:500]
            truncated |= bool(sheet.max_row and sheet.max_row > MAX_SHEET_ROWS)
            pages += split_parts(lines, f'sheet {sheet.title}', header)
    finally:
        book.close()
        if formulas:
            formulas.close()
    return pages, truncated


def _slide_lines(slide):
    def shapes(items):
        for shape in items:
            if getattr(shape, 'shapes', None) is not None:  # a group
                yield from shapes(shape.shapes)
            elif getattr(shape, 'has_table', False) and shape.has_table:
                for row in shape.table.rows:
                    yield _row([_cell(cell.text) for cell in row.cells])
            elif getattr(shape, 'has_text_frame', False) and shape.has_text_frame:
                yield from shape.text_frame.text.splitlines()
    yield from (line for line in shapes(slide.shapes) if line.strip())
    if slide.has_notes_slide and slide.notes_slide.notes_text_frame and slide.notes_slide.notes_text_frame.text.strip():
        yield 'Speaker notes: ' + _cell(slide.notes_slide.notes_text_frame.text)


def extract_pages(file_field, filename):
    """(sha256, parts, truncated) of a file. A part is a PDF page, sheet, slide or section, at most MAX_PAGE_CHARS long."""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED:
        raise ValidationError({'file': 'Supported knowledge formats: PDF, DOCX, XLSX, XLSM, PPTX, CSV, TXT.'})
    with file_field.open('rb') as stream:
        raw = stream.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValidationError({'file': 'Knowledge file exceeds the 32 MB processing limit.'})
    digest = hashlib.sha256(raw).hexdigest()
    pages = []
    truncated = False
    if suffix == '.pdf':
        import pymupdf
        with pymupdf.open(stream=raw, filetype='pdf') as document:
            truncated = len(document) > MAX_PAGES
            for index in range(min(len(document), MAX_PAGES)):
                pages += split_parts(document[index].get_text().splitlines(), f'page {index + 1}')
    elif suffix == '.docx':
        from docx import Document
        pages = split_parts(_word_lines(Document(io.BytesIO(raw))), 'document')
    elif suffix in ('.xlsx', '.xlsm'):
        pages, truncated = _excel_pages(raw)
    elif suffix == '.pptx':
        from pptx import Presentation
        slides = list(Presentation(io.BytesIO(raw)).slides)
        truncated = len(slides) > MAX_PAGES
        for number, slide in enumerate(slides[:MAX_PAGES], start=1):
            pages += split_parts(_slide_lines(slide), f'slide {number}')
    else:
        text = raw.decode('utf-8-sig', errors='replace')
        lines = ([_row([_cell(cell) for cell in row]) for row in csv.reader(io.StringIO(text))] if suffix == '.csv'
                 else text.splitlines())
        pages = split_parts(lines, 'document', next((line for line in lines if line), '')[:500] if suffix == '.csv' else '')
    return digest, pages[:MAX_PARTS], truncated or len(pages) > MAX_PARTS


def process_source(source):
    """Persist parse state; no AI call and no approval inference."""
    source.status = 'processing'
    source.save(update_fields=['status', 'updated_at'])
    document = source.project_document or source.crs_revision.document
    file_field = document.file if source.project_document else document.pdf_file
    filename = (document.original_filename or file_field.name) if source.project_document else file_field.name
    try:
        if not file_field:
            raise ValueError('Source has no stored file.')
        digest, pages, truncated = extract_pages(file_field, filename)
        source.content_sha256 = digest
        source.extracted_pages = pages
        source.status = 'ready' if pages and not truncated else 'needs_review'
        source.error = ('Extracted text exceeded processing limits; review the source.' if truncated else
                        '' if pages else 'No embedded text found; scanned documents need review.')
    except ValidationError as exc:
        source.status = 'failed'
        source.error = str(exc)[:300]
        source.extracted_pages = []
    except Exception:  # storage/parser internals must not be returned to clients
        source.status = 'failed'
        source.error = 'Source could not be processed. Check the file and retry.'
        source.extracted_pages = []
    source.save(update_fields=['status', 'error', 'content_sha256', 'extracted_pages', 'updated_at'])
    return source


def source_available(source, user):
    from apps.rbac.action_policy import module_action_allowed
    if source.project_document_id:
        return not source.project_document.is_deleted
    from apps.pid_checker_v2.models import PidEngineeringEvidenceLink
    return (module_action_allowed(user, 'crs_documents', 'read')
            and module_action_allowed(user, 'pid_analysis', 'read')
            and PidEngineeringEvidenceLink.objects.filter(
                project_id=source.project_id, revision_id=source.crs_revision_id).exists())


def source_hash_matches(source):
    if not source.content_sha256:
        return False
    file_field = source.project_document.file if source.project_document_id else source.crs_revision.document.pdf_file
    if not file_field:
        return False
    digest = hashlib.sha256()
    count = 0
    try:
        with file_field.open('rb') as stream:
            for chunk in iter(lambda: stream.read(65536), b''):
                count += len(chunk)
                if count > MAX_BYTES:
                    return False
                digest.update(chunk)
    except (FileNotFoundError, OSError):
        return False
    return digest.hexdigest() == source.content_sha256


def retrieve(project, question, user, *, limit=5):
    from .project_models import ProjectKnowledgeSource
    terms = set(re.findall(r'[a-z0-9]{3,}', question.casefold()))
    matches = []
    sources = ProjectKnowledgeSource.objects.filter(project=project, status='ready').select_related(
        'project_document', 'crs_revision__chain', 'crs_revision__document',
    ).order_by('-created_at')[:200]
    for source in sources:
        if not source_available(source, user):
            continue
        for page in source.extracted_pages:
            excerpt = str(page.get('text', ''))
            score = sum(1 for term in terms if term in excerpt.casefold())
            if score:
                matches.append((score, source, page))
    matches.sort(key=lambda item: (-item[0], item[1].pk, item[2].get('location', '')))
    citations = []
    integrity = {}
    for _, source, page in matches:
        if source.pk not in integrity:
            integrity[source.pk] = source_hash_matches(source)
        if integrity[source.pk]:
            citations.append(citation(source, page))
        if len(citations) >= limit:
            break
    return citations


def citation(source, page):
    if source.crs_revision_id:
        revision = source.crs_revision
        title = revision.document.document_name
        revision_label = revision.revision_label
        approval = 'approved' if (revision.chain.status == 'approved' and revision.status == 'completed'
                                  and revision.document.status == 'completed') else 'unverified'
    else:
        title = source.project_document.title or source.project_document.original_filename
        revision_label = None
        approval = 'unverified'
    return {'source_id': source.pk, 'document': title, 'revision': revision_label,
            'location': page.get('location', 'document'), 'excerpt': str(page.get('text', ''))[:1200],
            'approval': approval, 'sha256': source.content_sha256}
