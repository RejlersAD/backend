"""RADAI_PROPOSAL_RULES section 2: a layout renders in its own fonts or the render stops."""
import tempfile
import unittest
from pathlib import Path

from docx import Document

from proposal_engine.convert import (
    Converter, FontNotInstalledError, font_fallback_findings, requested_fonts, _soffice,
)


def _document(path, font):
    document = Document()
    for style in ('Normal', 'Heading 1'):
        document.styles[style].font.name = font
    document.add_heading('Scope of work', 1)
    paragraph = document.add_paragraph('The survey covers the plant ')
    paragraph.add_run('and its utilities').font.name = font
    document.add_paragraph('➢ ☐')  # symbols fall back per character, as in Word
    document.save(path)
    return path


@unittest.skipUnless(_soffice(), 'LibreOffice is not installed')
class FontLockTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        self.converter = Converter(self.folder / 'cache', backend='libreoffice')

    def test_a_font_the_server_lacks_stops_the_render(self):
        source = _document(self.folder / 'missing.docx', 'Radai Missing Sans')
        self.assertIn('Radai Missing Sans', requested_fonts(source))
        with self.assertRaises(FontNotInstalledError) as stop:
            self.converter.to_pdf(source)
        self.assertIn('Radai Missing Sans', str(stop.exception))
        self.assertIn('never substitutes', str(stop.exception))

    def test_installed_fonts_render_and_text_reading_skips_the_check(self):
        installed = _document(self.folder / 'installed.docx', 'DejaVu Sans')
        self.assertTrue(Path(self.converter.to_pdf(installed)).exists())
        missing = _document(self.folder / 'read.docx', 'Radai Missing Sans')
        self.assertTrue(Path(self.converter.to_pdf(missing, check_fonts=False)).exists())


class DraftFontFallbackTests(unittest.TestCase):
    def test_exact_open_source_fallbacks_are_review_findings_only_when_enabled(self):
        wanted = {'Arial', 'Calibri', 'Cambria', 'Courier', 'Symbol', 'Verdana'}
        actual = ['LiberationSans', 'Carlito', 'Caladea', 'LiberationMono', 'OpenSymbol']
        rejected, findings = font_fallback_findings(wanted, actual, allow=False)
        self.assertEqual(set(rejected), set(actual))
        self.assertEqual(findings, [])
        rejected, findings = font_fallback_findings(wanted, actual, allow=True)
        self.assertEqual(rejected, [])
        self.assertTrue(any(item[0] == 'WARN' and item[1] == 'FONT_FALLBACK'
                            and 'Calibri rendered as Carlito' in item[2] for item in findings))

    def test_unknown_substitution_remains_a_blocker_even_in_draft_mode(self):
        rejected, findings = font_fallback_findings(
            {'Calibri'}, ['Unknown Sans'], allow=True,
        )
        self.assertEqual(rejected, ['Unknown Sans'])
        self.assertEqual(findings, [])
