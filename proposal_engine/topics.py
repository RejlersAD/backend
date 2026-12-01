"""Thomas's Technical Proposal folder layout (DEC-TP-001): one document per topic.

A past bid's Technical Proposal folder (Rejlers layout: one Execution Plan with chapters, an org
chart, a list of deliverables, ...) is restructured into the layout the Sales Proposal Engineering
department works with:

    03_Proposal/
        1. Budgetary Proposal/
        2. Technical Proposal/
            Cover Letter/  Executive Summary/  Understanding of Scope/  Methodology & Approach/
            Project Execution Plan/  Deliverables/  Project Schedule/  Project Organization Chart/
            Key Personnel & CVs/  Company Profile/  Relevant Project References/
            Assumptions & Exclusions/  Appendices/ (unpriced SoF, appendices, other past-bid files)
        4. Bid Review/

Each topic document is a copy of the source document that keeps only that topic's chapters, so
styles, numbering, headers, footers and page layout are the company's own. A topic the past bid
has no document for is built from the company template. The other past-bid files are filed by
`routes` (CVs, schedules, references, ...), else under `rest`. The copied folder still carries the
past bid's identification and text; the folder update then replaces them for this bid.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

from docx import Document
from docx.oxml.ns import qn

from .writeback import find_anchor


def _keep_chapters(source, target, chapters):
    """Copy `source` to `target` keeping only the given chapters. Returns the chapters found."""
    document = Document(str(source))
    body = document.element.body
    keep, found = set(), []
    for chapter in chapters:
        located = find_anchor(document, chapter['anchor'], chapter.get('until'))
        if not located:
            continue
        anchor, _, elements = located
        keep.add(anchor)
        keep.update(elements)
        found.append(chapter['anchor'])
    if not found:
        return []
    final = body.find(qn('w:sectPr'))
    for element in list(body.iterchildren()):
        if element is final or element in keep:
            continue
        body.remove(element)
    settings = document.settings.element
    if settings.find(qn('w:updateFields')) is None:
        settings.append(settings.makeelement(qn('w:updateFields'), {qn('w:val'): 'true'}))
    Path(target).parent.mkdir(parents=True, exist_ok=True)
    document.save(str(target))
    return found


def restructure(source_root, target_root, layout, *, excluded=(), variant_markers=(), fallback=None):
    """Build Thomas's layout from a past bid's Technical Proposal folder.

    Returns (created, findings): created is [{'name', 'from', 'chapters'}]; findings are
    (severity, code, message). Files used to build a topic document (and compiled outputs or
    variant copies) are not copied; every other file is filed by `layout['routes']`, else under
    `layout['rest']`. `fallback(name, target)` builds a topic document the past bid lacks.
    """
    source_root, target_root = Path(source_root), Path(target_root)
    files = sorted(path for path in source_root.rglob('*') if path.is_file())
    rel = {path: path.relative_to(source_root).as_posix() for path in files}
    variant = re.compile('|'.join(variant_markers), re.I) if variant_markers else None

    def pick(pattern):
        for path in files:
            if re.search(pattern, rel[path], re.I) and path.suffix.casefold() in ('.docx', '.xlsx') \
                    and not (variant and variant.search(path.stem)):
                return path
        return None

    created, findings, used = [], [], set()
    for document in layout.get('documents') or []:
        name = document['name']
        source = pick(document['from'])
        if source is None:
            if fallback and fallback(name, target_root / name):
                findings.append(('INFO', 'TOPIC_FROM_TEMPLATE',
                                 f"{name}: the past bid has no such document; built from the company template"))
                created.append({'name': name, 'from': 'company template', 'chapters': []})
                continue
            severity = 'WARN' if document.get('optional') else 'ERROR'
            findings.append((severity, 'TOPIC_SOURCE_MISSING',
                             f"{name}: the past bid has no document matching /{document['from']}/; "
                             f"add the company template for it"))
            continue
        target = target_root / name if source.suffix.casefold() == '.docx' else target_root / Path(name).with_suffix(
            source.suffix)
        if document.get('chapters'):
            found = _keep_chapters(source, target, document['chapters'])
            if not found and fallback and fallback(name, target_root / name):
                findings.append(('INFO', 'TOPIC_FROM_TEMPLATE',
                                 f"{name}: none of its chapters were found in {rel[source]}; built from the company template"))
                created.append({'name': name, 'from': 'company template', 'chapters': []})
                continue
            if not found:
                findings.append(('WARN' if document.get('optional') else 'ERROR', 'TOPIC_CHAPTERS_MISSING',
                                 f"{name}: none of its chapters were found in {rel[source]}"))
                continue
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            found = []
        used.add(source)
        created.append({'name': target.relative_to(target_root).as_posix(), 'from': rel[source], 'chapters': found})
    for path in files:
        relative = rel[path]
        if path in used or any(re.search(pattern, relative, re.I) for pattern in excluded):
            continue
        if any(re.search(document['from'], relative, re.I) for document in layout.get('documents') or []):
            continue   # other copies / PDFs of a document that became a topic document
        route = next((item['folder'] for item in layout.get('routes') or []
                      if re.search(item['match'], relative, re.I)), layout.get('rest') or '')
        target = target_root / route / relative if route else target_root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
    return created, findings


# --- documents from the Rejlers company template -----------------------------------------------

# Sales Proposal Engineering's bid folder structure. The Technical Proposal subfolders each hold
# their document; the folder names come from the department's structure and are not translated.
PROPOSAL_FOLDERS = ['1. Budgetary Proposal', '2. Technical Proposal', '4. Bid Review']
INTERNAL_FOLDERS = ['1. Discipline Inputs', '2. KOM Presentation', '3. Sub-Contractor Quotes', '4. Costing Sheet',
                    "5. TQ's"]

# Documents RADAI generates (chapter headings = the drafted parts write-back fills). Topics without
# drafted content (Executive Summary, Project Organization Chart, Key Personnel & CVs, Company
# Profile, Relevant Project References, Assumptions & Exclusions) get only their folder: the
# company's own documents are uploaded there and are never generated.
TEMPLATE_CHAPTERS = {
    'Understanding of Scope/Understanding of Scope.docx': ['DEFINITIONS', 'INTRODUCTION', 'OBJECTIVE',
                                                           'SCOPE OF SERVICES'],
    'Methodology & Approach/Methodology & Approach.docx': ['ENGINEERING EXECUTION'],
    'Project Execution Plan/Project Execution Plan.docx': [
        'PROJECT SUCCESS FACTORS', 'EXECUTION OVERVIEW', 'PROJECT CONTROL', 'COMMUNICATION & MANAGEMENT PLAN',
        'DOCUMENT AND DATA MANAGEMENT PLAN', 'QUALITY MANAGEMENT PLAN', 'HEALTH, SAFETY AND ENVIRONMENT (HSE) PLAN'],
    'Project Schedule/Project Schedule.docx': ['WORK SCHEDULE'],
    'Appendices/Appendices.docx': ['APPENDIX I – EXECUTION OVERVIEW'],
}
TOPIC_FOLDERS = ['Cover Letter', 'Executive Summary', 'Understanding of Scope', 'Methodology & Approach',
                 'Project Execution Plan', 'Deliverables', 'Project Schedule', 'Project Organization Chart',
                 'Key Personnel & CVs', 'Company Profile', 'Relevant Project References', 'Assumptions & Exclusions',
                 'Appendices']
COVER_LETTER = 'Cover Letter/Cover Letter.docx'
DELIVERABLES = 'Deliverables/Deliverables.docx'
FEES = 'Appendices/SoF.docx'


def _shade(cell, fill):
    properties = cell._tc.get_or_add_tcPr()
    shading = properties.makeelement(qn('w:shd'), {qn('w:val'): 'clear', qn('w:color'): 'auto', qn('w:fill'): fill})
    properties.append(shading)


def _style(document, *names):
    available = {style.name for style in document.styles}
    return next((name for name in names if name in available), None)


def _letter_facts(quote_ref, facts):
    facts = dict(facts or {})
    return {'quote_ref': quote_ref, 'client': facts.get('client') or '[Client]',
            'rft_number': facts.get('rft_number'), 'revision': facts.get('revision') or '0',
            'date': facts.get('date') or '[Date]', 'tender_title': facts.get('tender_title') or '[Tender title]',
            'validity_days': facts.get('validity_days')}


def template_document(name, target, authored_config, quote_ref, facts=None):
    """One of Thomas's documents from the Rejlers template; False for a name it does not know.

    Each document has the Rejlers letterhead, header and footer and its chapter headings with a
    body and a list paragraph in the company styles; the folder update then writes the drafted
    proposal into the chapters, the Deliverables Register and the unpriced Schedule of Fees.
    """
    from .authored import _body_document, letter_document

    target = Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if name == COVER_LETTER:
        letter_document(authored_config, _letter_facts(quote_ref, facts), target)
        return True
    if name not in TEMPLATE_CHAPTERS and name not in (DELIVERABLES, FEES):
        return False
    doc = _body_document(authored_config, quote_ref)
    settings = doc.settings.element
    if settings.find(qn('w:updateFields')) is None:
        settings.append(settings.makeelement(qn('w:updateFields'), {qn('w:val'): 'true'}))
    body_style = _style(doc, 'Normal Indent', 'Normal')
    if name in TEMPLATE_CHAPTERS:
        list_style = _style(doc, 'List Bullet', 'List Paragraph')
        for chapter in TEMPLATE_CHAPTERS[name]:
            doc.add_heading(chapter, 1)
            # Paragraph samples in the company styles; replaced by the drafted text.
            doc.add_paragraph('[To be written for this tender]', style=body_style)
            doc.add_paragraph('[List item]', style=list_style)
    elif name == DELIVERABLES:
        doc.add_heading('DELIVERABLES LIST', 1)
        doc.add_paragraph('SOW 1: [Scope package]', style=body_style)
        table = doc.add_table(rows=3, cols=3)
        table.style = _style(doc, 'Table Grid')
        for cell, text in zip(table.rows[0].cells, ('Sr. No', 'Deliverable Title', 'Remarks')):
            cell.text = text
            cell.paragraphs[0].runs[0].bold = True
            _shade(cell, 'FFC000')
        table.rows[1].cells[1].text = '[Discipline]'
        table.rows[1].cells[1].paragraphs[0].runs[0].bold = True
        for cell in table.rows[1].cells:
            _shade(cell, 'FDE9D9')
        table.rows[2].cells[1].text = '[Deliverable]'
    else:
        doc.add_heading('UNPRICED SCHEDULE OF FEES', 1)
        doc.add_paragraph('LUMP SUM COST', style=body_style)
        doc.add_paragraph('PACKAGE-1 ([Scope package])', style=body_style)
        table = doc.add_table(rows=3, cols=6)
        table.style = _style(doc, 'Table Grid')
        for cell, text in zip(table.rows[0].cells, ('ITEM', 'DESCRIPTION', 'QTY', 'UNIT', 'RATE', 'TOTAL (USD)')):
            cell.text = text
            cell.paragraphs[0].runs[0].bold = True
            _shade(cell, 'D9E2F3')
        for cell, text in zip(table.rows[1].cells, ('1', '[Work package]', 'Quoted', 'Quoted', 'Quoted', 'Quoted')):
            cell.text = text
        total = table.rows[2].cells[0].merge(table.rows[2].cells[3])
        total.text = 'TOTAL LUMP SUM PRICE'
        table.rows[2].cells[4].text = 'USD'
        table.rows[2].cells[5].text = 'Quoted'
        doc.add_paragraph('Prices are submitted separately in the commercial proposal.', style=body_style)
    doc.save(str(target))
    return True


def template_names():
    return [COVER_LETTER, *list(TEMPLATE_CHAPTERS)[:3], DELIVERABLES, *list(TEMPLATE_CHAPTERS)[3:], FEES]


def default_folder(target_root, authored_config, quote_ref, facts=None):
    """Thomas's Technical Proposal folder built from the Rejlers template (no past bid available).

    Returns the created paths, relative to `target_root` (one subfolder per topic).
    """
    target_root = Path(target_root)
    created = []
    for name in template_names():
        if template_document(name, target_root / name, authored_config, quote_ref, facts):
            created.append(name)
    return created
