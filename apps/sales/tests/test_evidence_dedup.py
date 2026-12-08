"""Evidence printed once: an Office file is left out only when its same-named PDF is attached."""
from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.sales.proposal_evidence import without_office_duplicates


def files(*names):
    return [SimpleNamespace(name=name) for name in names]


def names(uploads):
    return [upload.name for upload in uploads]


class OfficePdfDedupTests(SimpleTestCase):
    def test_office_file_with_same_named_pdf_is_skipped(self):
        printed, skipped = without_office_duplicates(files('Experience.pptx', 'Experience.pdf',
                                                           'OrgChart.docx', 'OrgChart.pdf'))
        self.assertEqual(names(printed), ['Experience.pdf', 'OrgChart.pdf'])
        self.assertEqual(names(skipped), ['Experience.pptx', 'OrgChart.docx'])

    def test_case_and_spacing_of_the_name_are_ignored(self):
        printed, skipped = without_office_duplicates(files('FEED Experience List .pptx', 'FEED experience list.pdf'))
        self.assertEqual(names(printed), ['FEED experience list.pdf'])
        self.assertEqual(names(skipped), ['FEED Experience List .pptx'])

    def test_unrelated_files_are_kept_even_when_a_pdf_exists(self):
        printed, skipped = without_office_duplicates(files('Resources.pdf', 'TOC_Rejlers.docx', 'Rates.xlsx'))
        self.assertEqual(skipped, [])
        self.assertEqual(len(printed), 3)

    def test_pdf_under_the_windows_short_name_replaces_its_office_file(self):
        printed, skipped = without_office_duplicates(files(
            'Org. Chart Q-101505.docx', 'ORGCHA~1.DOC.pdf', 'Resources.pdf', 'TOC_Rejlers.docx',
            '2507 RAD ME References.docx', '2507RA~1.DOC.pdf'))
        self.assertEqual(names(skipped), ['Org. Chart Q-101505.docx', '2507 RAD ME References.docx'])
        self.assertEqual(names(printed), ['ORGCHA~1.DOC.pdf', 'Resources.pdf', 'TOC_Rejlers.docx', '2507RA~1.DOC.pdf'])

    def test_short_name_must_match_the_extension(self):
        printed, skipped = without_office_duplicates(files('Org Chart.pptx', 'ORGCHA~1.DOC.pdf'))
        self.assertEqual(skipped, [])

    def test_ambiguous_short_name_keeps_every_file(self):
        printed, skipped = without_office_duplicates(files('Org Chart 2024.docx', 'Org Chart 2025.docx',
                                                           'ORGCHA~1.DOC.pdf'))
        self.assertEqual(skipped, [])
        self.assertEqual(len(printed), 3)

    def test_office_file_without_a_pdf_is_kept(self):
        printed, skipped = without_office_duplicates(files('Experience.pptx', 'Experience.docx'))
        self.assertEqual(names(printed), ['Experience.pptx', 'Experience.docx'])
        self.assertEqual(skipped, [])
