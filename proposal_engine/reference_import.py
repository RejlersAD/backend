"""Split an approved reference proposal (Word) into per-section approved text.

The reference follows the submission layout: a cover section, the covering letter, the contents
frame, then for every item a divider frame followed by its content. Each divider is matched to a
tender section by its number ("2 Commercial Registration Certificate") or, for unnumbered front
documents, by its title. Inside an item, a heading that names one of its sub-items or HSE folders
("Master schedule", "24.a Folder 3: Incident Reporting") starts that sub-item's text; text before
the first such heading stays with the item. The layout itself (cover, contents, dividers) is never
imported: it comes from the Rejlers layout template.

Returns per section key {'blocks': rich blocks, 'divider': divider title or None}; a sub-item
printed inside its parent has empty blocks and no divider.
"""
from __future__ import annotations

import re

from docx import Document

from .rich_blocks import element_blocks, w

NUMBER = re.compile(r'^([A-Z]?\d+(?:\.[a-z0-9]+)*)\s+(.+)$')
FOLDER = re.compile(r'\bFolder\s+(\d+)\b', re.I)


class ReferenceImportError(ValueError):
    pass


def _text(element):
    return ' '.join(''.join(t.text or '' for t in element.iter(w('t'))).split())


def _norm(value):
    return re.sub(r'[^a-z0-9]+', ' ', str(value or '').casefold()).strip()


def _is_frame(element):
    return element.tag == w('tbl') and len(list(element.iter(w('drawing')))) == 2


def _is_spacer(element):
    if element.tag != w('p') or _text(element):
        return False
    spacing = element.find(f'{w("pPr")}/{w("spacing")}')
    return spacing is not None and spacing.get(w('lineRule')) == 'exact' and spacing.get(w('line')) == '20'


def _style(element):
    style = element.find(f'{w("pPr")}/{w("pStyle")}') if element.tag == w('p') else None
    return style.get(w('val')) if style is not None else ''


def _frame_title(frame):
    rows = frame.findall(w('tr'))
    return _text(rows[1]) if len(rows) >= 2 else _text(frame)


def _match_divider(title, sections, used):
    match = NUMBER.match(title)
    if match:
        found = [s for s in sections if str(s.get('number') or '') == match[1] and s['key'] not in used]
        if found:
            return found[0], 'number'
    found = [s for s in sections if _norm(s['title']) == _norm(title) and s['key'] not in used]
    if found:
        return found[0], 'title'
    return None, None


def _child_for(heading, children):
    folder = FOLDER.search(heading)
    if folder:
        for child in children:
            if child.get('hse_folder') and int(child['hse_folder'][0]) == int(folder[1]):
                return child
        return None
    text = _norm(NUMBER.match(heading)[2] if NUMBER.match(heading) else heading)
    for child in children:
        title = _norm(child['title'])
        if title and (text == title or text.startswith(title + ' ') or title.startswith(text + ' ')):
            return child
    return None


def split_reference(path, sections):
    """{section key: {'blocks', 'divider'}} and a report [(key, how matched, text)]."""
    from .inputs import refuse

    refuse('Imported approved proposal text')
    document = Document(path)
    elements = [e for e in document.element.body if e.tag != w('sectPr')]
    cover_end = next((i for i, e in enumerate(elements) if e.find(f'{w("pPr")}/{w("sectPr")}') is not None), None)
    if cover_end is None:
        raise ReferenceImportError('The reference has no cover section.')
    frames = [i for i, e in enumerate(elements) if _is_frame(e) and i > cover_end]
    if len(frames) < 2:
        raise ReferenceImportError('The reference has no contents frame and item dividers.')
    result, report = {}, []
    letter = next((s for s in sections if s['kind'] == 'letter'), None)
    letter_elements = elements[cover_end + 1:frames[0]]
    while letter_elements and _is_spacer(letter_elements[-1]):
        letter_elements.pop()
    if letter and letter_elements:
        result[letter['key']] = {'blocks': element_blocks(letter_elements), 'divider': None}
        report.append((letter['key'], 'letter', _text(letter_elements[0])[:60]))
    used = set()
    children_of = {}
    for section in sections:
        if section.get('parent'):
            children_of.setdefault(section['parent'], []).append(section)
    for position, index in enumerate(frames[1:], 1):
        title = _frame_title(elements[index])
        section, how = _match_divider(title, sections, used)
        if section is None:
            raise ReferenceImportError(f'The divider "{title}" matches no tender section.')
        used.add(section['key'])
        stop = frames[position + 1] if position + 1 < len(frames) else len(elements)
        chunk = elements[index + 1:stop]
        if chunk and _is_spacer(chunk[0]):
            chunk = chunk[1:]
        if chunk and _is_spacer(chunk[-1]) and stop < len(elements):
            chunk = chunk[:-1]   # the next divider's page break
        report.append((section['key'], how, title))
        owner, groups = section, {section['key']: []}
        free_children = [c for c in children_of.get(section['key'], [])]
        for element in chunk:
            heading = _text(element) if _style(element).startswith(('Heading', 'heading')) else ''
            child = _child_for(heading, free_children) if heading else None
            if child is not None and child['key'] not in used:
                owner = child
                used.add(child['key'])
                groups[child['key']] = []
                report.append((child['key'], 'heading', heading))
            groups[owner['key']].append(element)
        for key, group in groups.items():
            result[key] = {'blocks': element_blocks(group), 'divider': title if key == section['key'] else None}
    # Sub-items the reference prints inside their parent's text (no divider, no heading of their own).
    for section in sections:
        if section.get('parent') in result and section['key'] not in result:
            result[section['key']] = {'blocks': [], 'divider': None}
            report.append((section['key'], 'inside parent', ''))
    return result, report


def reference_digest(path):
    import hashlib

    with open(path, 'rb') as handle:
        return hashlib.sha256(handle.read()).hexdigest()

