"""Content index of RADAI-managed project files, for retrieval-augmented chat (RAG).

Every file version uploaded to a project folder is split into passages (by PDF page, Excel sheet or
Word section, then into overlapping windows) and stored as ReplicaChunk rows. Chat retrieves the
passages that best match a question: Postgres full-text ranking when the database is PostgreSQL,
a portable term score otherwise (tests). Only the current version of non-deleted files is searched,
and only within one project folder, so access stays exactly that of the folder.

Indexing runs in the background after an upload; `python manage.py index_project_files` backfills.
Soft-coded knobs below.
"""
import io
import logging
import re
import threading

from django.conf import settings
from django.db import close_old_connections, connection, transaction
from django.db.models import F

from .models import ReplicaChunk, ReplicaEntry

logger = logging.getLogger(__name__)

INDEXABLE = ('.pdf', '.xlsx', '.xlsm', '.docx', '.txt', '.csv', '.md')
MAX_FILE_BYTES = 60 * 1024 * 1024   # larger files are not indexed
MAX_PDF_PAGES = 400
MAX_SHEET_ROWS = 3000
CHUNK_CHARS = 1400
CHUNK_OVERLAP = 200
MAX_CHUNKS_PER_FILE = 2500
SEARCH_CONFIG = 'english'           # Postgres text-search configuration (stemming)
STOPWORDS = {'the', 'and', 'for', 'from', 'with', 'this', 'that', 'into', 'file', 'files', 'folder', 'project',
             'please', 'what', 'which', 'where', 'show', 'give', 'list', 'all', 'are', 'there', 'about', 'can',
             'you', 'tell', 'does', 'have', 'has', 'was', 'were', 'will', 'shall', 'should', 'any', 'our', 'its'}


# --------------------------------------------------------------------------- extraction

def extract_sections(name, data):
    """[(location, text)] for a file: one per PDF page, Excel sheet or Word document."""
    lower = name.lower()
    if lower.endswith('.pdf'):
        import pdfplumber
        out = []
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            for number, page in enumerate(pdf.pages[:MAX_PDF_PAGES], start=1):
                text = (page.extract_text() or '').strip()
                if text:
                    out.append((f'page {number}', text))
        return out
    if lower.endswith(('.xlsx', '.xlsm')):
        from openpyxl import load_workbook
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        out = []
        for sheet in book.worksheets:
            rows = []
            for row in sheet.iter_rows(max_row=MAX_SHEET_ROWS, values_only=True):
                # Blanks between values stay, so a value never moves under another column's heading.
                cells = ['' if cell is None else str(cell).strip() for cell in row]
                while cells and not cells[-1]:
                    cells.pop()
                if cells:
                    rows.append(' | '.join(cells))
            if rows:
                out.append((f'sheet {sheet.title}'[:64], '\n'.join(rows)))
        return out
    if lower.endswith('.docx'):
        import docx
        document = docx.Document(io.BytesIO(data))
        parts = [p.text for p in document.paragraphs if p.text.strip()]
        for table in document.tables:
            for row in table.rows:
                cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                if cells:
                    parts.append(' | '.join(cells))
        return [('document', '\n'.join(parts))] if parts else []
    text = data.decode('utf-8-sig', errors='replace').strip()
    return [('text', text)] if text else []


def split(text):
    """Overlapping windows, broken at line ends where possible."""
    text = re.sub(r'[ \t]+', ' ', text).strip()
    if len(text) <= CHUNK_CHARS:
        return [text] if text else []
    pieces, start = [], 0
    while start < len(text):
        end = min(len(text), start + CHUNK_CHARS)
        if end < len(text):
            cut = text.rfind('\n', start + CHUNK_CHARS // 2, end)
            end = cut if cut > start else end
        pieces.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(end - CHUNK_OVERLAP, start + 1)
    return [piece for piece in pieces if piece]


# --------------------------------------------------------------------------- indexing

def indexable(entry):
    return (not entry.is_directory and entry.deleted_at is None and entry.current_version_id
            and entry.name.lower().endswith(INDEXABLE) and (entry.size_bytes or 0) <= MAX_FILE_BYTES)


def index_entry(entry):
    """(Re)build the passages of a file's current version. Returns the number of passages."""
    entry = ReplicaEntry.objects.select_related('current_version').get(pk=entry.pk)
    if not indexable(entry):
        ReplicaChunk.objects.filter(entry=entry).delete()
        return 0
    if ReplicaChunk.objects.filter(version_id=entry.current_version_id).exists():
        return ReplicaChunk.objects.filter(version_id=entry.current_version_id).count()
    from . import managed
    try:
        sections = extract_sections(entry.name, managed.read_bytes(entry) or b'')
    except Exception as exc:  # noqa: BLE001 - an unreadable file is simply not searchable
        logger.info('Could not index %s: %s', entry.relative_path, exc)
        sections = []
    rows, position = [], 0
    for location, text in sections:
        pieces = split(text)
        for index, piece in enumerate(pieces, start=1):
            label = location if len(pieces) == 1 else f'{location} ({index}/{len(pieces)})'
            rows.append(ReplicaChunk(scope_id=entry.scope_id, entry=entry, version_id=entry.current_version_id,
                                     position=position, location=label[:64], text=piece))
            position += 1
            if position >= MAX_CHUNKS_PER_FILE:
                break
        if position >= MAX_CHUNKS_PER_FILE:
            break
    with transaction.atomic():
        ReplicaChunk.objects.filter(entry=entry).delete()
        ReplicaChunk.objects.bulk_create(rows, batch_size=500)
    return len(rows)


def schedule_index(entry):
    """Index a file after the upload commits (inline when FILE_REPLICA_JOBS_INLINE, e.g. tests)."""
    if not entry.name.lower().endswith(INDEXABLE):
        return
    if getattr(settings, 'FILE_REPLICA_JOBS_INLINE', False):
        index_entry(entry)
        return

    def work(entry_id=entry.pk):
        close_old_connections()
        try:
            index_entry(ReplicaEntry(pk=entry_id))
        except Exception:  # noqa: BLE001
            logger.exception('Background indexing failed for entry %s', entry_id)
        finally:
            close_old_connections()
    transaction.on_commit(lambda: threading.Thread(target=work, daemon=True, name=f'replica-index-{entry.pk}').start())


# --------------------------------------------------------------------------- retrieval

def terms_of(question):
    words = re.findall(r'[a-z0-9]{3,}', question.casefold())
    return list(dict.fromkeys(word for word in words if word not in STOPWORDS))[:24]


def search(scope, question, limit=6, per_file=2):
    """Best-matching passages of current, non-deleted files in one project folder."""
    terms = terms_of(question)
    if not terms:
        return []
    chunks = ReplicaChunk.objects.filter(scope=scope, entry__deleted_at__isnull=True,
                                         version_id=F('entry__current_version_id')).select_related('entry')
    if connection.vendor == 'postgresql':
        from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
        query = SearchQuery(' | '.join(terms), search_type='raw', config=SEARCH_CONFIG)
        vector = SearchVector('text', config=SEARCH_CONFIG)
        candidates = list(chunks.annotate(rank=SearchRank(vector, query)).filter(rank__gt=0).order_by('-rank')[:limit * 8])
        scored = [(chunk.rank, chunk) for chunk in candidates]
    else:
        scored = []
        for chunk in chunks.iterator():
            text = chunk.text.casefold()
            score = sum(text.count(term) for term in terms)
            if score:
                scored.append((score / (1 + len(text) / 2000), chunk))
    # A file whose name matches the question ranks higher.
    for index, (score, chunk) in enumerate(scored):
        name = chunk.entry.name.casefold()
        scored[index] = (score * (1 + 0.5 * sum(term in name for term in terms)), chunk)
    scored.sort(key=lambda item: -item[0])
    picked, per = [], {}
    for _score, chunk in scored:
        if per.get(chunk.entry_id, 0) >= per_file:
            continue
        per[chunk.entry_id] = per.get(chunk.entry_id, 0) + 1
        picked.append(chunk)
        if len(picked) >= limit:
            break
    return picked


def coverage(scope):
    """(files indexed, files indexable) for a folder: shown to chat so it can say what it cannot search."""
    files = [entry for entry in ReplicaEntry.objects.filter(scope=scope, deleted_at__isnull=True, is_directory=False)
             if entry.name.lower().endswith(INDEXABLE)]
    indexed = set(ReplicaChunk.objects.filter(scope=scope).values_list('version_id', flat=True).distinct())
    return sum(1 for entry in files if entry.current_version_id in indexed), len(files)
