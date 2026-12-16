"""Per-section submission files for a submission-order tender (a tender that asks for its items "each in
separate sections (not in one file)").

The zip holds one PDF per tender item, cut from the combined PDF by the section pages the build
recorded, so both always show the same content (a binder build is also stamped "internal review
only"; a PDF converted from the Word file is not). A row with sub-parts becomes a folder with one
PDF per sub-part; the client's original blank forms go in their own folder for signing.
Items with nothing printed are left out of the zip and listed in the missing-items report, which is
stored beside the zip and never inside it.
"""
from __future__ import annotations

import io
import re
import zipfile

INTERNAL_MARK = 'INTERNAL REVIEW ONLY - not for submission'
_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _name(number, title, limit=90):
    number = str(number or '')
    number = number.zfill(2) if number.isdigit() else number
    title = ' '.join(_UNSAFE.sub(' ', title or '').split()).rstrip('. ')
    return f'{number} {title[:limit].rstrip(". ")}'.strip()


def _pages(section_pages, keys):
    """1-based page numbers of the given sections, in binder order, without repeats."""
    pages = []
    for key in keys:
        start, end = (section_pages.get(key) or (None, None))
        if start:
            pages.extend(page for page in range(start, end + 1) if page not in pages)
    return pages


def _pdf(source, pages):
    import pymupdf

    runs = []
    for page in pages:
        if runs and page == runs[-1][1] + 1:
            runs[-1][1] = page
        else:
            runs.append([page, page])
    out = pymupdf.open()
    for start, end in runs:
        out.insert_pdf(source, from_page=start - 1, to_page=end - 1)
    # A LibreOffice PDF shares one resource dictionary across all pages: give each page only the
    # resources it draws, so a section file does not carry every image of the binder.
    for page in out:
        page.clean_contents(sanitize=True)
    data = out.tobytes(garbage=4, deflate=True)
    out.close()
    return data


def section_units(config):
    """The archive entries in submission order: (folder or None, file name, section keys)."""
    sections = config['sections']
    children = {}
    for section in sections:
        if section.get('parent'):
            children.setdefault(section['parent'], []).append(section)
    # The covering letter alone: the cover page and contents belong to the combined binder only.
    units = [(None, _name('00', 'Covering Letter'), [s['key'] for s in sections if s['kind'] == 'letter'])]
    for section in sections:
        if section.get('parent') or section['kind'] in ('cover', 'letter', 'toc'):
            continue
        name = _name(section.get('number'), section['title'])
        if not children.get(section['key']):
            units.append((None, name, [section['key']]))
            continue
        # The item's own pages (its divider and any text printed before its sub-items).
        units.append((name, name, [section['key']]))
        for child in children[section['key']]:
            file_name = _name(child.get('number'), child['title'])
            if child.get('hse_folder'):
                # The HSE questionnaire's evidence folders as real folders (the tender's HSE item).
                index, label = child['hse_folder']
                folder = f"{name}/{_name('Folder', f'{int(index):02d} {label}')}"
                if child.get('kind') == 'evidence':
                    units.append((folder, file_name, [child['key']]))
                    continue
                units.append((folder, file_name, [child['key']]))   # also printed at its own item
            units.append((name, file_name, [child['key']]))
    return units


def build_archive(config, pdf_path, section_pages, originals=None, originals_folder='Original Forms for Signing',
                  signed=None, signed_folder='Original Forms Signed'):
    """The zip bytes and its manifest (path, sections, page count per file). `originals`
    [(name, PDF bytes)] are the client's own blank forms, kept unchanged in their own folder;
    `signed` are copies of them signed for the bidder, in a folder of their own."""
    import pymupdf

    manifest = []
    buffer = io.BytesIO()
    with pymupdf.open(str(pdf_path)) as source, zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as archive:
        for folder, name, keys in section_units(config):
            pages = _pages(section_pages, keys)
            if not pages:
                continue
            path = f'{folder}/{name}.pdf' if folder else f'{name}.pdf'
            archive.writestr(path, _pdf(source, pages))
            manifest.append({'path': path, 'sections': keys, 'pages': len(pages)})
        for folder_name, forms, flag in ((originals_folder, originals, 'original_form'),
                                         (signed_folder, signed, 'signed_form')):
            folder = _name('', folder_name)
            used = set()
            for name, data in forms or []:
                base = _name('', name) or 'Form'
                file_name, count = base, 1
                while file_name in used:
                    count += 1
                    file_name = f'{base} ({count})'
                used.add(file_name)
                path = f'{folder}/{file_name}.pdf'
                archive.writestr(path, data)
                with pymupdf.open(stream=data, filetype='pdf') as form:
                    manifest.append({'path': path, 'sections': [], 'pages': len(form), flag: True})
    return buffer.getvalue(), manifest


def missing_report(quote_ref, internal_ref, missing, findings, open_fields=None):
    """Plain-text missing-items report: every required item not yet complete, then every other
    finding that blocks publication."""
    lines = [f'{quote_ref} Technical Proposal - Missing Items Report (internal; RADAI {internal_ref})', '',
             'Every item listed here blocks publication. Items with nothing printed are not in the',
             'per-section zip.', '', 'REQUIRED ITEMS NOT COMPLETE']
    for entry in missing:
        lines.append(f"  {entry['number']:<8} {entry['title']} ({entry['reason']})")
        if entry.get('enclosed'):
            lines.append(f"           enclosed: {'; '.join(entry['enclosed'])}")
        lines += [f'           [ ] {item}' for item in entry.get('evidence') or []]
    if not missing:
        lines.append('  None')
    if open_fields is not None:
        lines += ['', f'OPEN FIELDS ({len(open_fields)}; each must be filled before publication)']
        for field in open_fields:
            lines.append(f"  {field['number']:<8} {field['section'][:60]}: {field['field']}")
        if not open_fields:
            lines.append('  None')
    other = [f for f in findings if f.get('severity') == 'ERROR' and f.get('code') not in (
        'REQUIRED_SECTION_MISSING', *(('UNRESOLVED_PROPOSAL_FIELD',) if open_fields is not None else ()))]
    lines += ['', 'OTHER BLOCKING FINDINGS']
    lines += [f"  [{f.get('code')}] {f.get('message')}" for f in other] or ['  None']
    return '\n'.join(lines) + '\n'


def stamp_internal(pdf_path, out_path=None):
    """Mark every page of the combined binder as the internal review copy (in place, or into
    `out_path`, leaving the clean PDF unchanged)."""
    import pymupdf

    with pymupdf.open(str(pdf_path)) as doc:
        for page in doc:
            rect = page.rect
            page.insert_textbox(pymupdf.Rect(36, 6, rect.width - 36, 22), INTERNAL_MARK, fontsize=8,
                                fontname='helv', color=(0.8, 0, 0), align=pymupdf.TEXT_ALIGN_CENTER)
        data = doc.tobytes(garbage=3, deflate=True)
    with open(out_path or pdf_path, 'wb') as handle:
        handle.write(data)
    return data
