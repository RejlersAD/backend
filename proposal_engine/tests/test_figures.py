"""Tender figures placed in the method statement (DEC-TP-001).

Run: python -m unittest proposal_engine.tests.test_figures   (from backend/)
"""
import unittest

from proposal_engine.figures import package_code, place_figures, scan_images, select_figures

BLOCKS = [
    {'type': 'part', 'text': 'SCOPE OF SERVICES'},
    {'type': 'heading', 'level': 2, 'text': 'SCOPE 1: P14462 – FIREWATER'},
    {'type': 'paragraph', 'text': 'Scope 1 text.'},
    {'type': 'heading', 'level': 2, 'text': 'SCOPE 2: P11733 – CLOSED DRAIN'},
    {'type': 'paragraph', 'text': 'Scope 2 text.'},
    {'type': 'part', 'text': 'ENGINEERING EXECUTION'},
    {'type': 'paragraph', 'text': 'Engineering text.'},
    {'type': 'part', 'text': 'PROJECT CONTROL'},
]


def figure(identifier, source, caption, kind='image', page=1):
    return {'id': identifier, 'source': source, 'caption': caption, 'kind': kind, 'page': page, 'sha': identifier}


class PlaceFiguresTests(unittest.TestCase):
    def test_figures_follow_their_package_and_are_renumbered_in_document_order(self):
        figures = [figure('F1', '02_RFT/2. SOW - P11733/TOR.pdf', 'Fig 1.2.1 SCHEMATIC OF PROJECT OBJECTIVE'),
                   figure('F2', '02_RFT/8. SOW - P14462/P14462-14-99-93-0601-1.pdf', 'Figure 5.4: ASAB Camp'),
                   figure('F3', '02_RFT/Attachment/Site Location.pdf', 'Location Map', kind='page')]
        packages = [{'key': 'P14462'}, {'key': 'P11733'}]
        blocks, placed = place_figures(BLOCKS, figures, packages)
        order = [(b['type'], b.get('text')) for b in blocks]
        self.assertEqual(order[3], ('figure', 'Figure 1: ASAB Camp'))                 # after scope 1 text
        self.assertEqual(order[6], ('figure', 'Figure 2: SCHEMATIC OF PROJECT OBJECTIVE'))
        engineering = order.index(('part', 'ENGINEERING EXECUTION'))
        self.assertEqual(order[engineering + 2], ('figure', 'Figure 3: Location Map'))  # no package: engineering
        self.assertEqual(len(placed), 3)
        self.assertEqual(blocks[3]['citations'], ['F2'])

    def test_headings_are_matched_by_title_and_standalone_tor_figures_follow_their_file(self):
        blocks = [{'type': 'part', 'text': 'SCOPE OF SERVICES'},
                  {'type': 'heading', 'level': 2, 'text': 'SCOPE 1: P11732'},
                  {'type': 'heading', 'level': 2, 'text': 'SCOPE 2: CLOSED DRAIN CROSSOVER'},
                  {'type': 'paragraph', 'text': 'Scope 2 text.'},
                  {'type': 'heading', 'level': 2, 'text': 'SCOPE 3: CORE LAB MODIFICATIONS'},
                  {'type': 'paragraph', 'text': 'Scope 3 text.'},
                  {'type': 'part', 'text': 'ENGINEERING EXECUTION'}]
        # Scope 1 is missing from the package list; its absence must not shift scope 2's figure.
        packages = [{'key': 'P11733', 'title': 'Closed drain crossover'},
                    {'key': 'TOR-1', 'title': 'Core Lab modifications',
                     'items': [{'source_path': '03_TBs/TB-01/TOR FOR MODIFICATION WORKS AT ADNOC CORE LAB-1.pdf'}]}]
        figures = [figure('F1', '02_RFT/2. SOW - P11733/TOR.pdf', 'Schematic'),
                   figure('F2', '03_TBs/TB-01/TOR FOR MODIFICATION WORKS AT ADNOC CORE LAB-1.pdf', 'Key plan')]
        out, _ = place_figures(blocks, figures, packages)
        order = [b.get('text') for b in out]
        self.assertEqual(order.index('Figure 1: Schematic'), order.index('Scope 2 text.') + 1)
        self.assertEqual(order.index('Figure 2: Key plan'), order.index('Scope 3 text.') + 1)


class SelectionTests(unittest.TestCase):
    def test_bulletin_copy_wins_and_each_package_is_capped(self):
        authority = {'03_TBs/TB-02/P14460B-30-99-93-0601-STUDY-SOW-Updated.pdf': 0}
        candidates = [figure('A', '02_RFT/6. SOW - P14460/P14460-30-99-93-0601-FEED SOW.pdf', 'Figure 1 – Field Map'),
                      figure('B', '03_TBs/TB-02/P14460B-30-99-93-0601-STUDY-SOW-Updated.pdf', 'Figure 1 – Field Map')]
        chosen = select_figures(candidates, authority=lambda f: authority.get(f['source'], 1))
        self.assertEqual([f['id'] for f in chosen], ['B'])
        many = [figure(str(i), '02_RFT/8. SOW - P14462/TOR.pdf', f'Figure {i}: Plan {i}') for i in range(6)]
        self.assertEqual(len(select_figures(many, per_package=3)), 3)

    def test_package_codes_and_which_files_hold_project_figures(self):
        self.assertEqual(package_code('02_RFT/Doc/8. SOW - P14462/P14462-14-99-93-0601-1.pdf'), 'P14462')
        self.assertEqual(package_code('03_TBs/TB-02/P14460B-30-99-93-0601-STUDY-SOW-Updated.pdf'), 'P14460')
        self.assertTrue(scan_images('02_RFT/Doc/8. SOW - P14462/P14462-14-99-93-0601-1.pdf'))
        self.assertFalse(scan_images('02_RFT/Doc/8. SOW - P14462/Attachment - 4 -Draughting/30-99-95-0004-1.pdf'))


if __name__ == '__main__':
    unittest.main()
