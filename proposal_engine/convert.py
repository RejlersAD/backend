"""Render Office files to PDF. Uses Microsoft Office (COM) when available, else LibreOffice.

Office output matches how the baseline binder was produced; LibreOffice is the server fallback.
Results are cached by content hash so repeated builds do not re-render unchanged sources.
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

WORD_FORMATS = {'docx', 'doc', 'dotx', 'rtf'}
SLIDE_FORMATS = {'pptx', 'ppt'}
SHEET_FORMATS = {'xlsx', 'xls'}
RENDER_VERSION = b'4'  # bump when conversion settings change so cached renders are not reused

OPEN_FONT_FALLBACKS = {
    'arial': 'Liberation Sans',
    'calibri': 'Carlito',
    'cambria': 'Caladea',
    'courier': 'Liberation Mono',
    'couriernew': 'Liberation Mono',
    'symbol': 'OpenSymbol',
    'verdana': 'Liberation Sans',
}


class ConversionError(RuntimeError):
    pass


class FontNotInstalledError(ConversionError):
    """A Word document asks for a font the renderer does not have; the layout is never substituted."""


def _font_key(name):
    name = re.sub(r'^[A-Z]{6}\+', '', name or '')
    return re.sub(r'[^a-z0-9]', '', re.split(r'[-,]', name)[0].casefold())


def requested_fonts(source):
    """Every font family a Word document names: run, style, numbering and theme fonts."""
    names = set()
    with zipfile.ZipFile(source) as archive:
        for part in archive.namelist():
            if re.match(r'word/(document|styles|numbering|header\d*|footer\d*|footnotes|endnotes|theme/theme\d*)\.xml$',
                        part):
                xml = archive.read(part).decode('utf-8', 'ignore')
                for fonts in re.findall(r'<w:rFonts\b[^>]*>', xml):
                    names.update(re.findall(r'w:(?:ascii|hAnsi|cs|eastAsia)="([^"]+)"', fonts))
                names.update(re.findall(r'<a:latin typeface="([^"]+)"', xml))
    return {name for name in names if name.strip()}


def substituted_fonts(source, pdf):
    """Fonts in the rendered PDF that the source document never asked for (renderer substitutes)."""
    import pymupdf

    wanted = {_font_key(name) for name in requested_fonts(source)}

    def requested(name):
        key = _font_key(name)
        return any(want and (key.startswith(want) or want.startswith(key)) for want in wanted)

    found = set()
    with pymupdf.open(str(pdf)) as document:
        for page in document:
            others = {font[3] for font in page.get_fonts() if not requested(font[3])}
            if not others:
                continue
            # A symbol the requested font lacks (an arrow or box) falls back per character, as in
            # Word; text printed in another font is a substitution.
            for block in page.get_text('rawdict')['blocks']:
                for line in block.get('lines', []):
                    for span in line['spans']:
                        if not requested(span['font']) and any(_is_text(char['c']) for char in span['chars']):
                            found.add(re.sub(r'^[A-Z]{6}\+', '', span['font']))
    return sorted(found)


def font_fallback_findings(wanted, actual, *, allow=False):
    """Return unapproved substitutions and review findings for approved metric fallbacks."""
    requested = {_font_key(name): name for name in wanted}
    approved = set()
    findings = []
    for requested_key, requested_name in requested.items():
        fallback = OPEN_FONT_FALLBACKS.get(requested_key)
        fallback_key = _font_key(fallback)
        matches = {name for name in actual
                   if fallback and (_font_key(name).startswith(fallback_key)
                                    or fallback_key.startswith(_font_key(name)))}
        if allow and fallback and matches:
            approved.update({_font_key(name) for name in matches})
            findings.append((
                'WARN', 'FONT_FALLBACK',
                f'{requested_name} rendered as {fallback}; review visual spacing before approval.',
            ))
    unapproved = sorted(
        name for name in actual
        if _font_key(name) not in approved
    )
    return unapproved, findings if allow else []


def _is_text(char):
    code = ord(char) if char else 0
    return not (code < 0x21 or 0x2000 <= code <= 0x2BFF or 0xE000 <= code <= 0xF8FF or code >= 0x1F000
                or 0x25A0 <= code <= 0x25FF)


def _soffice():
    for candidate in (shutil.which('soffice'), shutil.which('libreoffice'),
                      r'C:\Program Files\LibreOffice\program\soffice.exe'):
        if candidate and Path(candidate).exists():
            return candidate
    return None


class Converter:
    def __init__(self, cache_dir, backend='auto', allow_open_font_fallbacks=False):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.backend = backend
        self._apps = {}
        self.allow_open_font_fallbacks = allow_open_font_fallbacks
        self._font_findings = []

    def available(self):
        if self.backend in ('auto', 'office'):
            try:
                import win32com.client  # noqa: F401
                return 'office'
            except ImportError:
                if self.backend == 'office':
                    return None
        return 'libreoffice' if _soffice() else None

    def to_pdf(self, source, update_fields=False, check_fonts=True):
        """Render `source`; `update_fields` refreshes TOC/page fields (generated documents only).

        Word layouts must render in their own fonts: when the renderer would substitute one, the
        render stops with FontNotInstalledError. `check_fonts=False` is only for reading text.
        """
        source = Path(source)
        ext = source.suffix.lower().lstrip('.')
        if ext == 'pdf':
            return source
        backend = self.available() or 'none'
        digest = hashlib.sha256(source.read_bytes() + bytes([update_fields, self.allow_open_font_fallbacks]) + RENDER_VERSION
                                + backend.encode()).hexdigest()[:20]
        target = self.cache_dir / f'{digest}.pdf'
        if target.exists() and target.stat().st_size:
            return target
        if backend == 'office':
            self._office(source, target, ext, update_fields)
        elif backend == 'libreoffice':
            outdir = self.cache_dir / 'lo'
            self._libreoffice(source, outdir / f'{digest}.pdf')
            if check_fonts and ext in {'docx', 'dotx'}:
                missing = substituted_fonts(source, outdir / f'{digest}.pdf')
                if missing:
                    wanted = ', '.join(sorted(requested_fonts(source)))
                    unapproved, findings = font_fallback_findings(
                        requested_fonts(source), missing,
                        allow=self.allow_open_font_fallbacks,
                    )
                    if unapproved:
                        raise FontNotInstalledError(
                            f'{source.name}: the layout needs fonts that are not installed on the render server '
                            f'(it would print in {", ".join(unapproved)} instead of {wanted}). Install the fonts; '
                            'RADAI never substitutes unapproved fonts.')
                    self._font_findings.extend(findings)
            os.replace(outdir / f'{digest}.pdf', target)
        else:
            raise ConversionError('No PDF converter available (install Microsoft Office or LibreOffice)')
        if not target.exists():
            raise ConversionError(f'{source.name}: converter produced no output')
        return target

    def font_findings(self):
        unique = {(severity, code, message) for severity, code, message in self._font_findings}
        return sorted(unique)

    def _app(self, progid):
        if progid not in self._apps:
            import pythoncom
            import win32com.client

            pythoncom.CoInitialize()
            app = win32com.client.DispatchEx(progid)
            try:
                app.DisplayAlerts = 0
            except Exception:
                pass
            self._apps[progid] = app
        return self._apps[progid]

    def _office(self, source, target, ext, update_fields=False):
        path = str(source.resolve())
        try:
            if ext in WORD_FORMATS:
                word = self._app('Word.Application')
                try:  # print/export exactly what the author saved; no field refresh on source documents
                    word.Options.UpdateFieldsAtPrint = bool(update_fields)
                    word.Options.UpdateLinksAtPrint = False
                except Exception:
                    pass
                document = word.Documents.Open(path, ConfirmConversions=False, ReadOnly=True,
                                               AddToRecentFiles=False, Visible=False)
                try:
                    if update_fields:
                        document.Fields.Update()
                        for toc in document.TablesOfContents:
                            toc.Update()
                    else:
                        # Freeze saved field results (TOC page refs etc.) for source documents;
                        # the change is never saved (document opened read-only, closed unsaved).
                        for story in document.StoryRanges:
                            story.Fields.Locked = True
                    document.ExportAsFixedFormat(str(target), 17)  # wdExportFormatPDF
                finally:
                    document.Close(False)
            elif ext in SLIDE_FORMATS:
                powerpoint = self._app('PowerPoint.Application')
                presentation = powerpoint.Presentations.Open(path, True, False, False)
                try:
                    presentation.SaveAs(str(target), 32)  # ppSaveAsPDF
                finally:
                    presentation.Close()
            elif ext in SHEET_FORMATS:
                excel = self._app('Excel.Application')
                workbook = excel.Workbooks.Open(path, ReadOnly=True)
                try:
                    workbook.ExportAsFixedFormat(0, str(target))
                finally:
                    workbook.Close(False)
            else:
                raise ConversionError(f'{source.name}: unsupported format .{ext}')
        except ConversionError:
            raise
        except Exception as error:
            raise ConversionError(f'{source.name}: Office conversion failed: {error}') from error

    def _libreoffice(self, source, target):
        outdir = self.cache_dir / 'lo'
        outdir.mkdir(exist_ok=True)
        # A private profile per converter lets parallel workers run soffice without profile locks.
        profile = (self.cache_dir / 'lo_profile').resolve().as_uri()
        result = subprocess.run([_soffice(), f'-env:UserInstallation={profile}', '--headless', '--norestore',
                                 '--convert-to', 'pdf', '--outdir', str(outdir), str(source)],
                                capture_output=True, timeout=600, check=False)
        produced = outdir / (source.stem + '.pdf')
        if result.returncode or not produced.exists():
            raise ConversionError(f'{source.name}: LibreOffice conversion failed ({result.returncode})')
        os.replace(produced, target)

    def close(self):
        for app in self._apps.values():
            try:
                app.Quit()
            except Exception:
                pass
        self._apps.clear()
