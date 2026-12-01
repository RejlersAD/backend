"""In-place update of the Technical Proposal folder (DEC-TP-001, Thomas specification gap 2).

The existing Rejlers Technical Proposal folder is the master template. Its Office files are
updated where they stand instead of being regenerated: only the XML parts that hold text are
rewritten (body, tables, text boxes, headers, footers, foot/endnotes, slides, shared strings),
and a replacement keeps the formatting of the run where the old text began. Every other part
of the package (styles, numbering, images, embedded objects, settings) is copied byte for byte.

Inputs are the folder, the identification of the bid the folder was prepared for ("old") and
of the bid being produced ("new"). Nothing is guessed: a value is replaced only where the old
value is known exactly and the new value is given; everything else is reported.
"""
from __future__ import annotations

import re
import shutil
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from lxml import etree

W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
A = 'http://schemas.openxmlformats.org/drawingml/2006/main'
X = 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'
XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'

# Text-bearing parts per package type: (part name pattern, paragraph tag, text tag).
PARTS = {
    '.docx': [(re.compile(r'^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$'),
               f'{{{W}}}p', f'{{{W}}}t')],
    '.docm': [(re.compile(r'^word/(document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$'),
               f'{{{W}}}p', f'{{{W}}}t')],
    '.pptx': [(re.compile(r'^ppt/(slides/slide|notesSlides/notesSlide|slideMasters/slideMaster|'
                          r'slideLayouts/slideLayout)\d+\.xml$'), f'{{{A}}}p', f'{{{A}}}t')],
    '.xlsx': [(re.compile(r'^xl/sharedStrings\.xml$'), f'{{{X}}}si', f'{{{X}}}t'),
              (re.compile(r'^xl/worksheets/sheet\d+\.xml$'), f'{{{X}}}is', f'{{{X}}}t'),
              (re.compile(r'^xl/(charts/chart\d+|drawings/drawing\d+)\.xml$'), f'{{{A}}}p', f'{{{A}}}t')],
}
EDITABLE = tuple(PARTS)
# Drawings inside Word documents (text boxes, SmartArt) also hold DrawingML paragraphs.
_DOCX_DRAWING = (re.compile(r'^word/(document|header\d*|footer\d*)\.xml$'), f'{{{A}}}p', f'{{{A}}}t')


@dataclass
class Rule:
    """One identification replacement. `pattern` is a compiled regex; `field` names the fact."""
    field: str
    pattern: re.Pattern
    new: str
    case: bool = False   # keep the case of the matched text (UPPER / Title / lower)


@dataclass
class FileResult:
    path: str
    status: str                      # updated | retained | not_applicable | stale_twin | not_editable | failed
    output: str = ''
    changes: list = field(default_factory=list)
    remaining: list = field(default_factory=list)
    note: str = ''


def _cased(template, value):
    if template.isupper():
        return value.upper()
    if template.istitle():
        return value.title()
    if template.islower():
        return value.lower()
    return value


def _apply(rule, matched):
    return _cased(matched, rule.new) if rule.case else rule.new


def _short_quote(quote):
    digits = re.sub(r'\D', '', quote or '')
    return digits


def _same_name(before, after):
    """The same name written fully or shortly ('ADNOC ONSHORE' / 'ADNOC', a title with a prefix).

    Replacing one by the other would degrade approved wording or duplicate a prefix
    ('C & F C & F ...'), so such values are left as they are.
    """
    a, b = ' '.join(before.casefold().split()), ' '.join(after.casefold().split())
    return a == b or a in b or b in a


def identification_rules(old, new):
    """Replacement rules for the bid identification.

    old/new: {'quote_ref', 'rft_number', 'rft_title', 'client'} (any may be missing).
    The quote reference is also replaced in its short forms used in Rejlers file and letter
    names ("Q1505", "(101505)").
    """
    rules = []
    old_quote, new_quote = old.get('quote_ref'), new.get('quote_ref')
    if old_quote and new_quote and old_quote != new_quote:
        old_digits, new_digits = _short_quote(old_quote), _short_quote(new_quote)
        rules.append(Rule('quote_ref', re.compile(rf'\bQ-?{old_digits}\b'), new_quote))
        rules.append(Rule('quote_ref', re.compile(rf'(?<![\dA-Za-z-]){old_digits}(?!\d)'), new_digits))
        if len(old_digits) == 6 and len(new_digits) == 6:
            rules.append(Rule('quote_ref', re.compile(rf'\bQ{old_digits[2:]}\b'), f'Q{new_digits[2:]}'))
    same_tender = bool(old.get('rft_number') and old.get('rft_number') == new.get('rft_number'))
    for name in ('rft_number', 'rft_title', 'client'):
        if name == 'rft_title' and same_tender:
            continue   # same tender: keep the approved title wording rather than a CRM paraphrase
        before, after = (old.get(name) or '').strip(), (new.get(name) or '').strip()
        if before and after and not _same_name(before, after):
            words = r'\s+'.join(re.escape(word) for word in before.split())
            boundary_start = r'\b' if before[:1].isalnum() else ''
            boundary_end = r'\b' if before[-1:].isalnum() else ''
            rules.append(Rule(name, re.compile(boundary_start + words + boundary_end, re.I), after,
                              case=name != 'rft_number'))
    return rules


def legacy_patterns(old, new):
    """Patterns whose presence after the update means old-bid information remains."""
    patterns = []
    if old.get('quote_ref') and old.get('quote_ref') != new.get('quote_ref'):
        patterns.append(('quote_ref', re.compile(rf'\bQ-?{_short_quote(old["quote_ref"])}\b|'
                                                 rf'(?<![\dA-Za-z-]){_short_quote(old["quote_ref"])}(?!\d)')))
    same_tender = bool(old.get('rft_number') and old.get('rft_number') == new.get('rft_number'))
    for name in ('rft_number', 'rft_title'):
        before = (old.get(name) or '').strip()
        if name == 'rft_title' and same_tender:
            continue
        if before and new.get(name) and not _same_name(before, str(new.get(name))):
            patterns.append((name, re.compile(r'\s+'.join(re.escape(w) for w in before.split()), re.I)))
    return patterns


# --- run-level replacement ---------------------------------------------------------------

def _own_text(paragraph, paragraph_tag, text_tag):
    """Text nodes of this paragraph, not of paragraphs nested in it (text boxes)."""
    return [node for node in paragraph.iter(text_tag)
            if next(node.iterancestors(paragraph_tag), None) is paragraph]


def _replace_in_paragraph(paragraph, paragraph_tag, text_tag, rules, location, changes):
    nodes = [node for node in _own_text(paragraph, paragraph_tag, text_tag) if node.text]
    if not nodes:
        return
    text = ''.join(node.text for node in nodes)
    edits = []
    for rule in rules:
        for match in rule.pattern.finditer(text):
            if any(start < match.end() and match.start() < end for start, end, _, _ in edits):
                continue   # an earlier rule already rewrote this text
            edits.append((match.start(), match.end(), _apply(rule, match.group(0)), rule.field))
    if not edits:
        return
    for start, end, replacement, name in sorted(edits, reverse=True):
        changes.append({'location': location, 'field': name, 'old': text[start:end], 'new': replacement})
        offset = 0
        first = True
        for node in nodes:
            node_start, node_end = offset, offset + len(node.text)
            offset = node_end
            if node_end <= start or node_start >= end:
                continue
            lo, hi = max(start, node_start) - node_start, min(end, node_end) - node_start
            if first:
                # The replacement takes the formatting of the run in which the old text begins.
                node.text = node.text[:lo] + replacement + node.text[hi:]
                first = False
            else:
                node.text = node.text[:lo] + node.text[hi:]
            node.set(XML_SPACE, 'preserve')
        # Offsets after this edit are unaffected because edits are applied from the end.


def _text_of(paragraph, paragraph_tag, text_tag):
    return ''.join(node.text or '' for node in _own_text(paragraph, paragraph_tag, text_tag))


def _part_specs(suffix):
    specs = list(PARTS.get(suffix, []))
    if suffix in ('.docx', '.docm'):
        specs.append(_DOCX_DRAWING)
    return specs


def update_package(source, target, rules, legacy=()):
    """Copy an OOXML package to `target`, applying `rules` to its text parts.

    Returns (changes, remaining): changes made, and legacy references still present.
    Parts without text, and the order and compression of every zip entry, are preserved.
    """
    source, target = Path(source), Path(target)
    suffix = source.suffix.casefold()
    specs = _part_specs(suffix)
    changes, remaining = [], []
    target.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source) as zin, zipfile.ZipFile(target, 'w') as zout:
        for info in zin.infolist():
            data = zin.read(info.filename)
            matching = [spec for spec in specs if spec[0].match(info.filename)]
            if matching:
                root = etree.fromstring(data)
                before = len(changes)
                for _, paragraph_tag, text_tag in matching:
                    for index, paragraph in enumerate(root.iter(paragraph_tag), 1):
                        location = f'{info.filename} paragraph {index}'
                        if rules:
                            _replace_in_paragraph(paragraph, paragraph_tag, text_tag, rules, location, changes)
                        text = _text_of(paragraph, paragraph_tag, text_tag)
                        for name, pattern in legacy:
                            for match in pattern.finditer(text):
                                remaining.append({'location': location, 'field': name, 'text': match.group(0)})
                if len(changes) > before:
                    data = etree.tostring(root, xml_declaration=True, encoding='UTF-8', standalone=True)
            out = zipfile.ZipInfo(info.filename, date_time=info.date_time)
            out.compress_type, out.external_attr, out.comment = info.compress_type, info.external_attr, info.comment
            zout.writestr(out, data)
    return changes, remaining


def renamed(name, rules):
    """The file name with the bid identification replaced (e.g. "Cov Page Q-101505.docx")."""
    stem, dot, ext = name.rpartition('.')
    if not dot:
        stem, ext = name, ''
    for rule in rules:
        if rule.field == 'quote_ref':
            stem = rule.pattern.sub(lambda match, rule=rule: _apply(rule, match.group(0)), stem)
    return f'{stem}.{ext}' if ext else stem


# --- folder ------------------------------------------------------------------------------

def update_folder(root, out_dir, old, new, *, not_applicable=(), excluded=(), pdf_text=None):
    """Update every applicable Office file of a Technical Proposal folder into `out_dir`.

    The source folder is never modified. `not_applicable` and `excluded` are regexes on the
    path relative to `root` (from the proposal standard config). `pdf_text(path)` optionally
    returns a PDF's text so legacy references in PDFs without an editable twin are reported.
    Returns a list of FileResult, in folder order.
    """
    root, out_dir = Path(root), Path(out_dir)
    if out_dir.resolve() == root.resolve() or root.resolve() in out_dir.resolve().parents:
        raise ValueError('The output folder must be outside the Technical Proposal folder.')
    rules = identification_rules(old, new)
    legacy = legacy_patterns(old, new)
    files = sorted((path for path in root.rglob('*') if path.is_file()),
                   key=lambda path: (path.parent.as_posix(), path.suffix.casefold() not in EDITABLE, path.name))
    stems = {}
    for path in files:
        stems.setdefault((path.parent, re.sub(r'[^a-z0-9]', '', path.stem.casefold())), []).append(path)
    results = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        suffix = path.suffix.casefold()
        destination = out_dir / Path(rel).parent / renamed(path.name, rules)
        if any(re.search(pattern, rel, re.I) for pattern in excluded):
            results.append(FileResult(rel, 'excluded', note='previous compiled output or superseded file'))
            continue
        if any(re.search(pattern, rel, re.I) for pattern in not_applicable):
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, destination)
            results.append(FileResult(rel, 'not_applicable', destination.relative_to(out_dir).as_posix(),
                                      note='section marked not applicable in the proposal standard'))
            continue
        if suffix in EDITABLE:
            try:
                changes, remaining = update_package(path, destination, rules, legacy)
            except (zipfile.BadZipFile, etree.XMLSyntaxError, KeyError) as error:
                results.append(FileResult(rel, 'failed', note=f'could not be read as {suffix}: {error}'))
                continue
            results.append(FileResult(rel, 'updated' if changes else 'retained',
                                      destination.relative_to(out_dir).as_posix(), changes, remaining))
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, destination)
        key = (path.parent, re.sub(r'[^a-z0-9]', '', path.stem.casefold()))
        twins = [other for other in stems.get(key, []) if other != path and other.suffix.casefold() in EDITABLE]
        if suffix == '.pdf' and twins:
            stale = FileResult(rel, 'stale_twin', destination.relative_to(out_dir).as_posix(),
                               note=f'PDF of {twins[0].name}; regenerate it from the updated file')
            if pdf_text and legacy:
                # Old-bid text visible in the PDF but absent from the editable file's text sits in
                # an image or shape (e.g. a cover title graphic) that cannot be updated as text.
                twin = next((r for r in results if r.path == twins[0].relative_to(root).as_posix()), None)
                if twin and not twin.changes and not twin.remaining:
                    stale.remaining = _pdf_legacy(pdf_text, path, rel, legacy)
                    if stale.remaining:
                        twin.note = 'previous bid text is in an image or shape; replace it by hand'
                        twin.remaining = [dict(item, location=f'{item["location"]} (image or shape)')
                                          for item in stale.remaining]
                        stale.remaining = []
            results.append(stale)
            continue
        remaining = _pdf_legacy(pdf_text, path, rel, legacy) if suffix == '.pdf' and pdf_text and legacy else []
        results.append(FileResult(rel, 'not_editable', destination.relative_to(out_dir).as_posix(),
                                  remaining=remaining, note=f'{suffix or "file"} kept as is'))
    return results


def _pdf_legacy(pdf_text, path, rel, legacy):
    try:
        text = pdf_text(path)
    except Exception:   # an unreadable PDF is reported as not editable, not as clean
        return []
    return [{'location': rel, 'field': name, 'text': match.group(0)}
            for name, pattern in legacy for match in pattern.finditer(text or '')]


def fact_checks(old, new):
    """Findings for facts that are stated in words and figures and so are not replaced."""
    out = []
    before, after = str(old.get('validity_days') or ''), str(new.get('validity_days') or '')
    if before and after and before != after:
        out.append(('ERROR', 'VALIDITY_MISMATCH',
                    f'The covering letter states an offer validity of {before} days; the tender requires {after} '
                    f'days. Update the figure and the words in the letter.'))
    for name, label in (('client', 'client'), ('rft_title', 'tender title'), ('rft_number', 'tender reference')):
        if new.get(name) and not old.get(name):
            out.append(('WARN', 'TEMPLATE_FACT_NOT_FOUND',
                        f'The {label} of the previous bid was not found in the folder, so it could not be '
                        f'replaced; check the cover, letter and qualification statement by hand.'))
    return out


def findings(results):
    """(severity, code, message) findings for the build report and the review summary."""
    out = []
    for result in results:
        if result.status == 'failed':
            out.append(('ERROR', 'TEMPLATE_UPDATE_FAILED', f'{result.path}: {result.note}'))
        if result.remaining:
            sample = ', '.join(sorted({item['text'] for item in result.remaining})[:3])
            out.append(('ERROR', 'LEGACY_REFERENCE_REMAINS',
                        f'{result.path}: {len(result.remaining)} reference(s) to the previous bid remain ({sample}); '
                        f'update them by hand'))
        if result.status == 'stale_twin':
            out.append(('WARN', 'PDF_TWIN_STALE', f'{result.path}: {result.note}'))
    return out


def change_log(results):
    """Markdown change log: one section per file, one row per replacement."""
    lines = ['# Technical Proposal folder update', '',
             '| Status | Files |', '|---|---|']
    for status in ('updated', 'retained', 'not_applicable', 'stale_twin', 'not_editable', 'excluded', 'failed'):
        count = sum(1 for result in results if result.status == status)
        if count:
            lines.append(f'| {status} | {count} |')
    for result in results:
        if not result.changes:
            continue
        lines += ['', f'## {result.path}', '', f'Saved as `{result.output}`', '',
                  '| Location | Field | Old | New |', '|---|---|---|---|']
        lines += [f"| {c['location']} | {c['field']} | {c['old']} | {c['new']} |" for c in result.changes]
    return '\n'.join(lines) + '\n'
