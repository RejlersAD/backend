"""Release checks for current-bid authored pages and controlled proposal exhibits."""
from collections import Counter
from pathlib import Path
import re

from .docxkit import fill_tokens
from .readers import docx_parts


QUOTE_REF = re.compile(r'\bQ\s*-?\s*(\d{6})\b', re.I)
PLACEHOLDER = re.compile(r'\bX{4,}\b|\{\{[^{}]+\}\}|\[(?:to be written|insert|tender figure not available)', re.I)
INTERNAL_COPY = re.compile(r'controlled internal draft|historical evidence approval|'
                           r'current-bid applicability and reuse approval|the tender \([^\n]+\) states\s*:|'
                           r'^\s*Tender instruction:|the bidder.s applicability declaration and any supporting', re.I | re.M)
EXPERIENCE = re.compile(r'experience|project references?|reference list|\bexperiance\b|\b(?:ME|Middle East) references?\b', re.I)
SUBMISSION_LETTER = re.compile(r'\b(?:cover(?:ing)?|submission|transmittal)[ -]+letter\b', re.I)
PROJECT_LABEL = re.compile(r'^\s*(?:RFT\s+Title|Project\s+(?:Title|Name))\s*:\s*(.+)', re.I | re.M)
RFT_LABEL = re.compile(r'^\s*(?:RFT|Tender)\s*(?:No\.?|Number)\s*:\s*(?:RF[QTP](?:\s*#\s*|\s+)(?=[A-Z0-9]))?([A-Z0-9/-]+)', re.I | re.M)
REVISION_LABEL = re.compile(r'\b(?:REV(?:ISION)?[. ]+)\s*(\d+)\b', re.I)
_IMAGE_EXTENSIONS = {'.png', '.jpeg', '.jpg', '.tiff', '.bmp'}


def _normalize(value):
    return ' '.join(str(value).split()).casefold()


def _text_findings(text, facts, *, identity=True, foreign=True):
    own = re.sub(r'\D', '', facts['quote_ref'])
    if foreign and any(value != own for value in QUOTE_REF.findall(text)):
        yield 'LEGACY_REFERENCE', 'Contains another proposal number.'
    if PLACEHOLDER.search(text):
        yield 'UNRESOLVED_PROPOSAL_FIELD', 'Contains an unresolved proposal field or drafting placeholder.'
    if INTERNAL_COPY.search(text):
        yield 'INTERNAL_CONTENT_IN_PROPOSAL', 'Contains internal review copy or an embedded tender citation.'
    if identity:
        rft = _normalize(facts.get('rft_number') or '')
        if rft and any(_normalize(value) != rft for value in RFT_LABEL.findall(text)):
            yield 'PROPOSAL_RFT_MISMATCH', 'Contains a different RFT number in a bid metadata field.'
        title = _normalize(facts['tender_title'])
        if any(_normalize(value) != title for value in PROJECT_LABEL.findall(text)):
            yield 'PROPOSAL_TITLE_MISMATCH', 'Contains a different title in a project or RFT metadata field.'


def file_text(path):
    if Path(path).suffix.lower() == '.docx':
        return '\n'.join(part['text'] + '\n' + part['hidden'] for part in docx_parts(path).values())
    if Path(path).suffix.lower() == '.pdf':
        import pymupdf

        with pymupdf.open(str(path)) as doc:
            return '\n'.join(page.get_text() for page in doc)
    return ''


def _stamp_digests(config):
    import pymupdf

    stamp = config.get('templates', {}).get('stamp') or {}
    digests = {bytes.fromhex(value) for value in stamp.get('archive_digests') or []}
    path = stamp.get('image')
    if path and Path(path).is_file():
        digests.add(pymupdf.Pixmap(str(path)).digest)
    return digests


def _has_stamp(path, digests):
    import pymupdf

    if not digests:
        return False
    if Path(path).suffix.lower() == '.pdf':
        with pymupdf.open(str(path)) as doc:
            return any(image.get('digest') in digests for page in doc for image in page.get_image_info(hashes=True))
    if Path(path).suffix.lower() == '.docx':
        from zipfile import ZipFile

        with ZipFile(path) as package:
            return any(pymupdf.Pixmap(package.read(name)).digest in digests for name in package.namelist()
                       if name.startswith('word/media/') and Path(name).suffix.lower() in _IMAGE_EXTENSIONS)
    return False


def _template_fields(facts):
    aliases = {'proposal_number': 'quote_ref', 'project_name': 'tender_title', 'client_name': 'client',
               'issue_date': 'date', 'tender_validity_days': 'validity_days'}
    return {key: value for key, value in facts.items() if isinstance(value, (str, int)) and not key.startswith('_')} | {
        key: facts[name] for key, name in aliases.items() if facts.get(name)}


def is_experience_evidence(record, section):
    return (record.get('proposal_support', {}).get('role') == 'experience' or section == 'experience'
            or bool(EXPERIENCE.search(record['name'])))


def _same_experience_content(first, second):
    page_number = re.compile(r'^[ \t]*(?:page[ \t]*)?\d{1,3}'
                             r'(?:[ \t]*(?:(?:of|/)[ \t]*\d{1,3}|\(\d{1,3}\)))?[ \t]*$', re.I | re.M)
    a, b = (re.findall(r'\w+', page_number.sub('', body).casefold()) for body in (first, second))
    if min(len(a), len(b)) < 200 or set(a) != set(b):
        return False
    left, right = Counter(a), Counter(b)
    if (left & right).total() / max(len(a), len(b)) < .975:
        return False
    phrases_a, phrases_b = (Counter(zip(*(words[index:] for index in range(5)))) for words in (a, b))
    return (phrases_a & phrases_b).total() / max(phrases_a.total(), phrases_b.total()) >= .90


def _prefer_editable_experience(accepted, records, excluded, converter, findings):
    for section, entries in records.items():
        paths = accepted[section]
        editable = [path for path, record in zip(paths, entries) if is_experience_evidence(record, section)
                    and Path(path).suffix.lower() == '.docx']
        if not editable or not any(is_experience_evidence(record, section) and Path(path).suffix.lower() == '.pdf'
                                   for path, record in zip(paths, entries)):
            continue
        # Compare the Word rendition so numbering, fields and captions are represented equally.
        copies = [file_text(converter.to_pdf(path, check_fonts=False)) for path in editable]
        for index in reversed(range(len(entries))):
            path, record = paths[index], entries[index]
            if Path(path).suffix.lower() != '.pdf' or not is_experience_evidence(record, section):
                continue
            text = file_text(path)
            if any(_same_experience_content(text, copy) for copy in copies):
                excluded[record['id']] = 'duplicate_of_editable_experience'
                paths.pop(index)
                entries.pop(index)
                findings.append(('INFO', 'EVIDENCE_DUPLICATE_SKIPPED',
                                 f"{record['name']}: the same experience record is included as editable Word content."))


def select_evidence_pages(config, path, entry, directory, findings):
    """Print only the pinned pages of a company file whose other pages repeat enclosed material.

    `evidence_page_selection` maps a file's SHA-256 to 1-based inclusive page ranges, so a new
    revision of the file is printed whole until its own selection is reviewed and pinned.
    """
    rules = config.get('evidence_page_selection') or {}
    if not rules or Path(path).suffix.lower() != '.pdf':
        return path
    from hashlib import sha256

    rule = rules.get(sha256(Path(path).read_bytes()).hexdigest())
    if not rule:
        return path
    import pymupdf

    target = Path(directory) / f"pages-{entry['id']}.pdf"
    with pymupdf.open(str(path)) as source:
        ranges = [(int(first), int(last)) for first, last in rule['pages']]
        if not ranges or any(not 1 <= first <= last <= len(source) for first, last in ranges):
            findings.append(('ERROR', 'EVIDENCE_PAGE_SELECTION_INVALID',
                             f"{entry['name']}: the pinned pages do not fit its {len(source)} pages."))
            return path
        with pymupdf.open() as selected:
            for first, last in ranges:
                selected.insert_pdf(source, from_page=first - 1, to_page=last - 1)
            selected.save(str(target))
    pages = ', '.join(f'{first}-{last}' if first != last else str(first) for first, last in ranges)
    findings.append(('INFO', 'EVIDENCE_PAGES_SELECTED', f"{entry['name']}: pages {pages} printed ({rule['reason']})."))
    return target


def _excluded_by_review(config, path):
    """The reviewed reason a company file is not printed, keyed by its SHA-256 (`evidence_exclusions`).

    Keyed by content, so a new revision of the file is printed again until it is reviewed.
    """
    rules = config.get('evidence_exclusions') or {}
    if not rules:
        return ''
    from hashlib import sha256

    rule = rules.get(sha256(Path(path).read_bytes()).hexdigest())
    return (rule or {}).get('reason', 'excluded after review') if rule else ''


def filter_evidence(config, facts, attachments, manifest, directory, findings, *, converter=None):
    """Resolve candidate revisions to printable annexes. Keep originals in the review registry."""
    accepted, records, excluded = {}, {}, {}
    sections = {s['key']: s for s in config['sections']}
    stamp = _stamp_digests(config)
    for key, entries in (manifest or {}).items():
        for entry, path in zip(entries, (attachments or {}).get(key, []), strict=True):
            name = entry['name']
            experience = is_experience_evidence(entry, key)
            if key == 'letter':
                excluded[entry['id']] = 'covering_letter_reference'
                continue
            if entry.get('reuse_status') == 'pending_approval':
                excluded[entry['id']] = 'historical_evidence_pending'
                continue
            text = file_text(path)
            if not experience and Path(path).suffix.lower() == '.docx' and '{{' in text:
                bound = directory / f"bound-{entry['id']}.docx"
                fill_tokens(path, bound, _template_fields(facts))
                path, text = bound, file_text(bound)
            defects = list(_text_findings(text, facts, identity=not experience, foreign=not experience))
            if SUBMISSION_LETTER.search(name):
                defects.append(('DUPLICATE_SUBMISSION_LETTER', 'A covering or submission letter belongs in internal review.'))
            if not experience and re.search(r'\b(?:historical|archived)\b', name, re.I):
                defects.append(('UNAPPROVED_HISTORICAL_ANNEX', 'Historical evidence requires current-bid approval.'))
            # A company template whose signed and sealed copy is approved for use keeps its seal.
            if not experience and not entry.get('approved_signature') and _has_stamp(path, stamp):
                defects.append(('UNAPPROVED_SIGNATURE_OR_STAMP', 'Contains the archived company seal.'))
            if defects:
                excluded[entry['id']] = defects[0][0].lower()
                section = sections.get(key, {}).get('title', key)
                findings.extend(('ERROR', code, f'{section} / {name}: {detail}') for code, detail in defects)
                continue
            # Tailored builds (DEC-TP-004) place company documents per tender item and print them complete.
            reason = None if facts.get('_tailored') else _excluded_by_review(config, path)
            if reason:
                excluded[entry['id']] = 'reviewed_exclusion'
                findings.append(('INFO', 'EVIDENCE_EXCLUDED_BY_REVIEW', f'{name}: not printed ({reason}).'))
                continue
            if not facts.get('_tailored'):
                path = select_evidence_pages(config, path, entry, directory, findings)
            accepted.setdefault(key, []).append(path)
            records.setdefault(key, []).append(entry)
    if converter:
        _prefer_editable_experience(accepted, records, excluded, converter, findings)
    return accepted, records, excluded


# Sentences about the draft itself, not commitments to COMPANY (Q-102142 Rev 26, about 12 places).
DRAFTING_NOTE = re.compile(
    r'\bsupplied (?:material|excerpts?|tender excerpts?|text|documents?)\b|\btender (?:bulletin )?excerpts supplied\b|'
    r'\b(?:in|of) this draft\b|\bthis draft\b|\bopen points?\b|\bsubject to (?:internal |further )?review\b|'
    r'\bpending (?:rejlers |internal )?management confirmation\b|\bmust be confirmed by (?:rejlers )?management\b|'
    r'\bbid planning data\b|\bno approved (?:company )?(?:text|wording)\b|^\s*tender applicability\b|'
    r'^\s*(?:drafting note|internal (?:note|review comment)|note to (?:author|bid team))\s*:|'
    # Review data, never client text (RADAI_PROPOSAL_RULES §8): approval state, estimates' labels,
    # the requirement check and the method library.
    r'\bplanning estimates?\b|\b(?:pending|awaiting|subject to)\s+(?:the\s+)?(?:engineer(?:ing)?|reviewer|internal|'
    r'management)\s+approval\b|\b(?:engineer|reviewer)\s+approval\b|\bnot\s+yet\s+approved\b|\bdraft\s+method\b|'
    r'\bmethod\s+library\b|\bneeds\s+checking\b|\b(?:source|sources)\s*:\s*\S|\breview\s+screen\b', re.I)
_SENTENCE = re.compile(r'(?<=[.!?])\s+(?=[A-Z"“(])')
# Marks and names that belong to the review data only: file names and approval marks inside a
# sentence are taken out of it (the sentence stays).
INTERNAL_MARK = re.compile(
    r'\s*[\[(]\s*(?:draft|unapproved|not approved|for (?:engineer|reviewer) approval|approval required|'
    r'needs checking|planning estimate)\s*[\])]|'
    r'\s*\(?["“]?(?:[\w.\-]+[/\\])*[\w.\-&]+\.(?:pdf|docx?|xlsx?|xlsm|msg|eml|zip|dwg|dxf|pptx?|csv)\b["”]?\)?', re.I)


def _without_drafting_notes(text):
    """(text, removed sentences and marks) with sentences about the draft, file names and approval
    marks removed."""
    kept, removed = [], []
    marks = [match.group(0).strip() for match in INTERNAL_MARK.finditer(text or '')]
    if marks:
        removed += marks
        text = re.sub(r'\s+([.,;:])', r'\1', INTERNAL_MARK.sub('', text or ''))
    for sentence in _SENTENCE.split(text or ''):
        (removed if DRAFTING_NOTE.search(sentence) else kept).append(sentence)
    return ' '.join(kept).strip(), removed


def _scrub_drafting_notes(block, section, findings):
    """The block with drafting commentary removed, or None when nothing printable remains."""
    removed = []
    if block.get('type') == 'table':
        block = dict(block)
        for key in ('columns', 'rows', 'caption_rows'):
            if key not in block:
                continue
            def scrub(cell):
                value, notes = _without_drafting_notes(str(cell or ''))
                removed.extend(notes)
                return value

            if key == 'rows':
                block[key] = [[scrub(cell) for cell in row] for row in block[key]]
            else:
                block[key] = [scrub(cell) for cell in block[key]]
        if removed:
            block.pop('cell_runs', None)
            if not any(any(row) for row in block.get('rows') or []):
                return None
    if block.get('type') in ('paragraph', 'bullets', 'heading', 'part') or block.get('items'):
        block = dict(block)
        if block.get('text'):
            text, gone = _without_drafting_notes(block['text'])
            if gone:
                removed += gone
                block['text'] = text
                block.pop('runs', None)
        if block.get('items'):
            items = []
            for item in block['items']:
                text, gone = _without_drafting_notes(str(item))
                removed += gone
                if text:
                    items.append(text)
            block['items'] = items
    if removed:
        findings.append(('WARN', 'DRAFTING_NOTE_REMOVED',
                         f'{section}: drafting commentary, file names or approval marks not printed: '
                         + ' | '.join(s[:160] for s in removed[:3])))
        if not (block.get('text') or block.get('items')) and block.get('type') != 'table':
            return None
    return block


def printable_blocks(blocks, section, facts, findings):
    usable = []
    for block in blocks:
        if block.get('internal_only'):
            continue
        block = _scrub_drafting_notes(block, section, findings)
        if block is None:
            continue
        if block.get('type') == 'figure' and not block.get('image_path'):
            findings.append(('ERROR', 'PROPOSAL_FIGURE_MISSING', f'{section}: referenced figure is unavailable.'))
            continue
        values = [str(block.get('text') or ''), *(str(value) for value in block.get('items') or []),
                  *(str(cell) for row in block.get('rows') or [] for cell in row)]
        text = '\n'.join(values)
        defects = list(_text_findings(text, facts, identity=False))
        if defects or block.get('type') == 'placeholder':
            findings.extend(('ERROR', code, f'{section}: {detail}') for code, detail in defects or [
                ('UNRESOLVED_PROPOSAL_FIELD', 'Contains a drafting placeholder.')])
            # A bid input the tender does not supply ("[Insert …]") stays visible in the draft so the
            # reviewer sees the field and its table; the error blocks publication until it is filled.
            if not (block.get('type') != 'placeholder' and _bid_input_only(text, defects)):
                continue
        usable.append(block)
    return without_empty_headings(usable, section, findings)


def _heading_level(block):
    if block.get('type') == 'part':
        return 0
    if block.get('type') == 'heading':
        return int(block.get('level') or 1)
    return None


def without_empty_headings(blocks, section='', findings=None):
    """Blocks without headings (or parts) that have no body before the next heading of their level.

    A heading prints only above content or "[Insert …]" fields (Rev 26: "Previous Experience" alone).
    """
    keep, has_body = [True] * len(blocks), {}
    open_levels = []          # (level, index) of headings still waiting for body text
    for index, block in enumerate(blocks):
        level = _heading_level(block)
        if level is None and block.get('type') == 'paragraph' and not str(block.get('text') or '').strip():
            continue   # a blank line is not content under a heading
        if level is None:
            for _, opened in open_levels:
                has_body[opened] = True
            continue
        while open_levels and open_levels[-1][0] >= level:
            open_levels.pop()
        open_levels.append((level, index))
    for index, block in enumerate(blocks):
        if _heading_level(block) is not None and not has_body.get(index):
            keep[index] = False
            if findings is not None:
                findings.append(('WARN', 'EMPTY_HEADING_NOT_PRINTED',
                                 f"{section}: \"{str(block.get('text') or '')[:80]}\" has no content and was not printed."))
    return [block for block, kept in zip(blocks, keep) if kept]


def _bid_input_only(text, defects):
    fields = PLACEHOLDER.findall(text)
    return (bool(fields) and all(field.casefold().startswith('[insert') for field in fields)
            and all(code == 'UNRESOLVED_PROPOSAL_FIELD' for code, _ in defects))


CURRENCY = r'(?:QAR|QR|USD|AED|EUR|SEK)'
PRICE = re.compile(rf'(?<![A-Za-z]){CURRENCY}\.?\s?\d[\d,]*(?:\.\d+)?|\b\d[\d,]*(?:\.\d+)?\s?(?:[kKmM]|mn|million|thousand)?'
                   rf'\s?{CURRENCY}(?![A-Za-z])')
# Technical files that legitimately state amounts: bank details, project reference values, audited accounts.
PRICE_EXEMPT = re.compile(r'\bbank\b|\breferences?\b|\bfinancial\s+statements?\b|\baudited\b', re.I)
INSERT_FIELD = re.compile(r'\[\s*insert\b', re.I)
REFERENCES_OR_CVS = re.compile(r'\breferences?\b|\bresumes?\b|\bcvs?\b|curriculum\s+vitae|\bexperience\b', re.I)
def scan_technical_files(pdf_path, page_map, config, findings, other_clients=None):
    """A submission-order tender's technical envelope carries no prices and no unfilled fields:
    every printed page (drafted pages and enclosed documents) is read; an amount with a currency
    or an "[Insert" field blocks publication. Another configured client's name on a drafted page
    (`other_clients`, a pattern) blocks too (enclosed references and CVs may name other clients).
    Pages without a text layer cannot be read and are left to the reviewer."""
    if not config.get('submission_form'):
        return
    import pymupdf

    by_key = {section['key']: section for section in config['sections']}

    def exempt(key):
        section = by_key.get(key) or {}
        parent = by_key.get(section.get('parent')) or {}
        return bool(PRICE_EXEMPT.search(f"{section.get('title', '')} {parent.get('title', '')}"))

    hits = {}
    with pymupdf.open(str(pdf_path)) as pdf:
        for item in page_map:
            text = pdf[item['page'] - 1].get_text()
            label = f"{(by_key.get(item['section']) or {}).get('number') or ''} " \
                    f"{(by_key.get(item['section']) or {}).get('title') or item['section']}".strip()
            if not exempt(item['section']) and (match := PRICE.search(text)):
                hits.setdefault(('PRICE_IN_TECHNICAL_ENVELOPE', label), []).append((item['page'], match.group(0)))
            if not item.get('editable') and (match := INSERT_FIELD.search(text)):
                hits.setdefault(('UNRESOLVED_PROPOSAL_FIELD', label), []).append((item['page'], match.group(0)))
            if (other_clients and item.get('editable') and not item.get('experience_evidence')
                    and not REFERENCES_OR_CVS.search(label) and (match := other_clients.search(text))):
                hits.setdefault(('OTHER_CLIENT_TEXT', label), []).append((item['page'], match.group(0)))
    details = {'PRICE_IN_TECHNICAL_ENVELOPE': 'an amount with a currency; prices belong in the commercial envelope only',
               'UNRESOLVED_PROPOSAL_FIELD': 'an unfilled "[Insert" field in an enclosed document',
               'OTHER_CLIENT_TEXT': "another client's name in drafted text"}
    for (code, label), pages in hits.items():
        shown = ', '.join(f'p. {page} "{value}"' for page, value in pages[:5])
        detail = details[code]
        findings.append(('ERROR', code, f'{label}: {detail} ({shown}{" …" if len(pages) > 5 else ""}).'))


def validate_outputs(pdf_path, master_path, page_map, config, facts, findings):
    import pymupdf
    from docx import Document

    with pymupdf.open(str(pdf_path)) as pdf:
        stamp = _stamp_digests(config)
        for item in page_map:
            if item.get('editable'):
                number = item['page']
                text = pdf[number - 1].get_text()
                experience = item.get('experience_evidence', False)
                defects = list(_text_findings(text, facts, identity=not experience, foreign=not experience))
                if stamp and not experience and any(
                        image.get('digest') in stamp for image in pdf[number - 1].get_image_info(hashes=True)):
                    defects.append(('UNAPPROVED_SIGNATURE_OR_STAMP', 'Contains the archived company seal.'))
                if item['section'] in {'cover', 'letter'} and item['source_page'] == 1:
                    for key, label in (('quote_ref', 'proposal number'), ('tender_title', 'project title'),
                                       ('rft_number', 'RFT number'), ('client', 'client name')):
                        value = facts.get(key)
                        # A reference number may wrap on the designed cover ("P05-\n01-216").
                        compact = (lambda s: re.sub(r'\s+', '', str(s)).casefold()) if key == 'rft_number' else _normalize
                        if not value or compact(value) not in compact(text):
                            defects.append(('PROPOSAL_IDENTITY_MISMATCH', f'Expected the current {label}.'))
                    revisions = REVISION_LABEL.findall(text)
                    if not revisions or any(int(value) != facts['revision'] for value in revisions):
                        defects.append(('PROPOSAL_REVISION_MISMATCH', 'Expected the current revision on the cover and letter.'))
                    dates = re.findall(r'\b\d{1,2}(?:st|nd|rd|th)?\s+[A-Za-z]+\s+\d{4}\b', text, re.I)
                    if not any(_normalize(re.sub(r'(?<=\d)(st|nd|rd|th)\b', '', value, flags=re.I).lstrip('0')) ==
                               _normalize(facts['date'].lstrip('0')) for value in dates):
                        defects.append(('PROPOSAL_DATE_MISMATCH', 'Expected the current issue date in the front matter.'))
                for code, detail in defects:
                    findings.append(('ERROR', code, f"{item['section']} (PDF page {number}): {detail}"))
    from .authored import other_client_names

    scan_technical_files(pdf_path, page_map, config, findings, other_clients=other_client_names(facts, config))
    document = Document(master_path)
    if document.settings.element.xpath('./w:documentProtection'):
        findings.append(('ERROR', 'PROPOSAL_MASTER_PROTECTED', 'The proposal Word master has editing protection.'))
    if not document.paragraphs or not document.tables:
        findings.append(('ERROR', 'PROPOSAL_MASTER_NOT_EDITABLE', 'Expected native editable paragraphs and tables.'))
