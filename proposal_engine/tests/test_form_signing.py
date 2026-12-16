"""Signing copies of a client's original forms for the bidder (synthetic, client-neutral forms).

Run: python -m unittest proposal_engine.tests.test_form_signing   (from backend/)
"""
import tempfile
import unittest
from pathlib import Path

import pymupdf
from PIL import Image

from proposal_engine.form_signing import MIN_SIGNATURE_HEIGHT, sign_copy


def form(lines, gap=24):
    doc = pymupdf.open()
    page = doc.new_page()
    y = 80
    for text in lines:
        if text is not None:
            page.insert_text((72, y), text, fontsize=10, fontname='helv')
        y += gap
    return doc.tobytes()


class FormSigningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.work = tempfile.TemporaryDirectory()
        cls.signature = Path(cls.work.name) / 'signature.png'
        Image.new('RGB', (600, 200), (20, 40, 160)).save(cls.signature)
        cls.stamp = Path(cls.work.name) / 'stamp.png'
        Image.new('RGB', (300, 300), (160, 40, 20)).save(cls.stamp)

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    NDA = ['For and on behalf of ACME CLIENT', 'Signed by ........................', 'Name: ......................',
           'Date: ......................', None, None,
           'For and on behalf of the Contractor', 'Signed by ........................', 'Name: ......................',
           'Job Title: ......................', 'Date: ......................']

    def sign(self, data, **kwargs):
        return sign_copy(data, signature=self.signature, clients=['ACME CLIENT'], name='Jane Doe',
                         position='Director', **kwargs)

    def test_only_the_bidder_lines_are_signed_and_filled(self):
        signed, report = self.sign(form(self.NDA), date='16 December 2026')
        self.assertEqual((report['signed'], report['client_lines_left_blank'], report['unassigned']), (1, 1, 0))
        page = pymupdf.open(stream=signed, filetype='pdf')[0]
        text = page.get_text()
        self.assertEqual(text.count('Jane Doe'), 1)
        self.assertEqual(text.count('Director'), 1)
        self.assertEqual(text.count('16 December 2026'), 1)
        images = page.get_image_info()
        self.assertEqual(len(images), 1)
        contractor = page.search_for('the Contractor')[0]
        self.assertGreater(images[0]['bbox'][1], contractor.y0)   # never on the client's block

    def test_dry_run_counts_without_placing(self):
        data = form(self.NDA)
        signed, report = self.sign(data, dry_run=True)
        self.assertEqual(report['signed'], 1)
        self.assertEqual(pymupdf.open(stream=signed, filetype='pdf')[0].get_image_info(), [])

    def test_a_tight_line_keeps_the_text_above_readable(self):
        lines = ['Declaration from the bidding contractor', 'Name of the authorized person: ....',
                 'Signature with official seal: ......']
        signed, report = sign_copy(form(lines, gap=14), signature=self.signature, clients=['ACME CLIENT'],
                                   stamp=self.stamp)
        page = pymupdf.open(stream=signed, filetype='pdf')[0]
        above = page.search_for('Name of the authorized person')[0]
        signature = max(page.get_image_info(), key=lambda i: (i['bbox'][2] - i['bbox'][0]) / (i['bbox'][3] - i['bbox'][1]))
        height = signature['bbox'][3] - signature['bbox'][1]
        self.assertGreaterEqual(signature['bbox'][1], above.y1 - 0.5)
        self.assertGreaterEqual(height, MIN_SIGNATURE_HEIGHT - 0.5)
        self.assertEqual((report['signed'], report['stamps']), (1, 1))


if __name__ == '__main__':
    unittest.main()
