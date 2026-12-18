"""The method statement's own table of contents stays readable: spaced lines, and a long list continues
on the next page instead of being squeezed onto one. Invented headings only."""
import tempfile
import unittest
from pathlib import Path

from docx import Document
from docx.shared import Pt


class MethodContentsTests(unittest.TestCase):
    def test_long_contents_are_spaced_and_continue_on_the_next_page(self):
        import pymupdf

        from proposal_engine.authored import _paged_section_document, contents_entries, load_authored_config
        from proposal_engine.convert import Converter

        blocks = []
        for chapter in range(1, 7):
            blocks.append({'type': 'part', 'text': f'Chapter {chapter} execution approach'})
            for scope in range(1, 12):
                blocks.append({'type': 'heading', 'level': 2, 'text': f'Scope {scope} design engineering of unit {chapter}'})
                blocks.append({'type': 'paragraph', 'text': 'Rejlers will deliver the engineering for this scope.'})
        section = {'key': 'execution', 'contents_title': 'PROJECT EXECUTION METHODOLOGY', 'numbered_headings': True}
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            converter = Converter(root / 'cache', 'libreoffice')
            if not converter.available():
                self.skipTest('LibreOffice required for a real Word-to-PDF render')
            path = _paged_section_document(load_authored_config(), section, {'blocks': blocks}, 'Q-100001',
                                           root / 'execution.docx', converter)
            entries = contents_entries(blocks)
            lines = [p for p in Document(str(path)).paragraphs if '\t' in p.text][:len(entries)]
            self.assertEqual(len(lines), len(entries))
            # Every line has space below it; each chapter line after the first has space above it.
            self.assertTrue(all(p.paragraph_format.space_after == Pt(4) for p in lines))
            chapters = [p for p, entry in zip(lines, entries) if entry[2] == 1]
            self.assertTrue(all(p.paragraph_format.space_before == Pt(8) for p in chapters[1:]))
            self.assertTrue(all(run.font.size >= Pt(9) for p in lines for run in p.runs))   # never squeezed
            with pymupdf.open(str(converter.to_pdf(path))) as pdf:
                texts = [page.get_text() for page in pdf]
            contents_pages = [index for index, text in enumerate(texts) if 'SCOPE 11 DESIGN ENGINEERING OF UNIT' in text
                              and index < 3]
            self.assertGreaterEqual(len(contents_pages), 2)   # the list continued on the next page
            # Page numbers point after the contents: the first chapter starts after the contents pages.
            first = lines[0].text.rsplit('\t', 1)[-1]
            self.assertTrue(first.isdigit() and int(first) > max(contents_pages) + 1, lines[0].text)


if __name__ == '__main__':
    unittest.main()
