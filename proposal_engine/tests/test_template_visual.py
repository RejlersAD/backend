"""Visual regression of the Rejlers template (user, 15 Dec 2026): the template is the same for every
client; a tender changes only content, section order, titles and the file split.

Each page type (cover, covering letter, contents, divider, text page, "Upload the ..." page) is
rendered by the engine's own code from fixed facts and compared with the approved image in
visual_baseline/. A layout change fails this test. Template files themselves are guarded at build
time by their approved digests (proposal_engine.authored.verify_template).

Run: python -m unittest proposal_engine.tests.test_template_visual   (from backend/)
Approve a deliberate template change: RADAI_APPROVE_TEMPLATE_BASELINE=1 (writes new baselines).
"""
import os
import tempfile
import unittest
from pathlib import Path

import pymupdf

from proposal_engine.authored import (cover_document, letter_document, load_authored_config,
                                      place_missing_documents, section_document, verify_template)
from proposal_engine.convert import Converter
from proposal_engine.docxkit import build_frontmatter

BASELINE = Path(__file__).parent / 'visual_baseline'
DPI = 36
# A pixel "differs" beyond this grey-level step; a page fails above this share of differing pixels.
STEP, TOLERANCE = 48, 0.004
FACTS = {'quote_ref': 'Q-100001', 'tender_title': 'Provision of Design and Drafting Services', 'revision': 1,
         'revision_line': 'REV 1, 15th DECEMBER 2026', 'client': 'Example Client', 'client_country': 'Qatar',
         'rft_number': 'RFQ-0001', 'date': '15 December 2026', 'validity_days': 120}
TOC = [(f'F{n}', 'Signed front document') for n in range(1, 5)] + [(str(n), f'Tender item {n}') for n in range(1, 30)]


def _grey(pdf, index):
    with pymupdf.open(str(pdf)) as document:
        page = document[index if index >= 0 else document.page_count + index]
        return page.get_pixmap(dpi=DPI, colorspace=pymupdf.csGRAY)


@unittest.skipUnless(Converter(tempfile.gettempdir()).available(), 'no Word/LibreOffice converter')
class TemplateVisualTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = load_authored_config()
        verify_template(cls.config)
        cls.folder = tempfile.TemporaryDirectory()
        cls.work = Path(cls.folder.name)
        cls.converter = Converter(cls.work / 'cache')

    @classmethod
    def tearDownClass(cls):
        cls.folder.cleanup()

    def pages(self):
        config, work = self.config, self.work
        cover = cover_document(config, FACTS, work / 'cover.docx')
        letter = letter_document({**config, 'rft_driven': True, 'submission_form': True}, FACTS, work / 'letter.docx')
        toc = build_frontmatter(config['templates']['divider'], TOC, [], work / 'toc.docx', exact_case=True,
                                toc_pages={number: 5 for number, _ in TOC})
        divider = build_frontmatter(config['templates']['divider'], [], ['F3 Delegation letter'],
                                    work / 'divider.docx', exact_case=True, include_toc=False)
        text = section_document(config, {'key': 'rft-8', 'title': 'Compliance'}, {'blocks': [
            {'type': 'part', 'text': 'COMPLIANCE WITH HSE PROCEDURES'},
            {'type': 'paragraph', 'text': 'Rejlers confirms full compliance with the HSE procedures of the tender. ' * 6}]},
            FACTS['quote_ref'], work / 'text.docx')
        files = {}
        place_missing_documents({**config, 'submission_form': True, 'sections': [
            {'key': 'rft-front-authority', 'kind': 'evidence', 'number': 'F3', 'title': 'Delegation letter'}]},
            files, {}, FACTS['quote_ref'], work / 'upload')
        return {'cover': (cover, 0), 'letter': (letter, 0), 'contents': (toc, 0), 'contents_last': (toc, -1),
                'divider': (divider, 0), 'text_page': (text, 0), 'upload_page': (files['rft-front-authority'], 0)}

    def test_page_types_match_the_approved_template(self):
        approve = os.environ.get('RADAI_APPROVE_TEMPLATE_BASELINE') == '1'
        BASELINE.mkdir(exist_ok=True)
        failures = []
        for name, (source, index) in self.pages().items():
            pixmap = _grey(self.converter.to_pdf(source, update_fields=False), index)
            path = BASELINE / f'{name}.png'
            if approve:
                pixmap.save(str(path))
                continue
            if not path.exists():
                failures.append(f'{name}: no approved baseline ({path.name})')
                continue
            approved = pymupdf.Pixmap(str(path))
            if (approved.width, approved.height) != (pixmap.width, pixmap.height):
                failures.append(f'{name}: page size changed')
                continue
            differing = sum(1 for a, b in zip(approved.samples, pixmap.samples) if abs(a - b) > STEP)
            share = differing / len(pixmap.samples)
            if share > TOLERANCE:
                failures.append(f'{name}: {share:.2%} of the page differs from the approved template')
        self.assertEqual(failures, [], 'Rejlers template changed:\n' + '\n'.join(failures))

    def test_every_page_we_author_keeps_header_logo_and_footer(self):
        pages = self.pages()
        for name in ('letter', 'text_page', 'upload_page'):
            source, index = pages[name]
            with pymupdf.open(str(self.converter.to_pdf(source))) as document:
                page = document[index]
                text = ' '.join(page.get_text().split())
                self.assertIn('Rejlers International Engineering Solutions AB', text, name)   # footer
                logo = [d for d in page.get_drawings() if d['rect'].y1 < 120 and d['rect'].x0 > 350]
                self.assertTrue(logo, f'{name}: Rejlers logo (top right) missing')
        for name in ('divider', 'contents', 'contents_last'):
            source, index = pages[name]
            with pymupdf.open(str(self.converter.to_pdf(source))) as document:
                page = document[index]
                banners = [info for info in page.get_image_info() if info['bbox'][2] - info['bbox'][0] > 300]
                self.assertGreaterEqual(len(banners), 2, f'{name}: top and bottom banners missing')

    def test_contents_entries_stay_inside_the_frame(self):
        source, _ = self.pages()['contents']
        with pymupdf.open(str(self.converter.to_pdf(source))) as document:
            self.assertEqual(document.page_count, 3)
            for page in document:
                banners = [info['bbox'] for info in page.get_image_info() if info['bbox'][2] - info['bbox'][0] > 300]
                lower = min((box[1] for box in banners if box[1] > page.rect.height / 2), default=page.rect.height)
                upper = max((box[3] for box in banners if box[3] < page.rect.height / 2), default=0)
                for block in page.get_text('blocks'):
                    if any(word in block[4] for word in ('Tender item', 'Signed front document')):
                        self.assertGreater(block[1], upper, f'entry under the top banner: {block[4][:40]}')
                        self.assertLess(block[3], lower, f'entry under the bottom banner: {block[4][:40]}')


if __name__ == '__main__':
    unittest.main()
