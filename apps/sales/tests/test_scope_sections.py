"""No-AI method statement: every scope of the tender is answered, in the tender's order, in the
parts written scope by scope (Introduction, Objective, Scope of Services). Invented tender values
only: no client documents or tender text."""
from django.test import SimpleTestCase

from apps.sales.tailored_authoring import (
    _scopes_missing, new_state, scope_documents, tailored_packages, tailored_section,
)
from proposal_engine.scope_reader import read_scope

ANALYSIS = {
    'classification': {'work_type': {'value': 'feed'}, 'contract_type': {'value': 'lump_sum', 'evidence': []}},
    'fields': {'client': [{'value': 'NWP'}]},
    'governing': {'review_cycle': {'value': '10 working days'}, 'duration': {'value': '6 months'}},
}
# Scope 1's document opens with a cover sheet and a contents list, as scope documents do.
SCOPE_1 = [(1, 'SCOPE OF WORK\n1\nIssued for Tender\nREV.\nDATE\nORIGINATOR\nDESCRIPTION'),
           (2, 'TABLE OF CONTENTS\n1.0\nINTRODUCTION ............................ 3\n2.0\n'
               'OBJECTIVE ............................... 3\n3.0\nSCOPE OF SERVICES ....................... 3'),
           (3, '1.0\nINTRODUCTION\nThe north tank farm has six crude storage tanks built in 1985.\n'
               '2.0\nOBJECTIVE\nTo restore the cathodic protection of every tank bottom.\n'
               '3.0\nSCOPE OF SERVICES\nThe CONSULTANT shall survey the existing anode beds.\n'
               'The CONSULTANT shall design the new impressed current system.')]


def package(number, title, background, objective, work):
    scope = {'background': [{'text': background, 'page': 1}], 'objectives': [{'text': objective, 'page': 1}],
             'work': [{'text': work, 'page': 2}], 'interfaces': [], 'deliverables': [], 'periods': [], 'headings': []}
    return {'number': number, 'code': f'P{number:04d}', 'title': title, 'duration': '', 'tor': '',
            'document_number': '', 'scope': scope, 'source': f'SOW {number}.pdf'}


PACKAGES = [
    {'number': 1, 'code': 'P0001', 'title': 'Tank bottom cathodic protection', 'duration': '', 'tor': '',
     'document_number': '', 'scope': read_scope(SCOPE_1), 'source': 'SOW 1.pdf'},
    package(2, 'Flare flow metering', 'The flare headers have ultrasonic meters that fail at low flow.',
            'To report flare flows within the required accuracy.', 'The CONSULTANT shall size the new flare meters.'),
    package(3, 'Laboratory upgrade', 'The field laboratory building is twenty years old.',
            'To bring the laboratory to current safety codes.', 'The CONSULTANT shall design the new fume hoods.'),
]
PARTS = ['DEFINITIONS', 'INTRODUCTION', 'OBJECTIVE', 'SCOPE OF SERVICES']


def method_statement():
    section = {'key': 'rft-2', 'number': '2', 'title': 'Project Execution Methodology', 'handler': 'execution',
               'kind': 'authored', 'evidence': [],
               'parts': [{'key': f'rft-2-{index}', 'heading': heading} for index, heading in enumerate(PARTS)]}
    return tailored_section(section, ANALYSIS, {'client': 'NWP', '_tailored_packages': PACKAGES}, {}, new_state())


def by_part(blocks):
    parts, current = {}, None
    for block in blocks:
        if block.get('type') == 'part':
            current = block['text'].upper()
            parts[current] = []
        elif current:
            parts[current].append(block)
    return parts


def scope_headings(blocks):
    return [(b['text'].split(':')[0], b.get('level')) for b in blocks
            if b.get('type') == 'heading' and b['text'].lower().startswith('scope ')]


class ScopeSectionTests(SimpleTestCase):
    def setUp(self):
        self.outcome = method_statement()
        self.parts = by_part(self.outcome['blocks'])

    def test_objective_lists_every_scope_from_scope_1_in_order(self):
        self.assertEqual([name for name, _ in scope_headings(self.parts['OBJECTIVE'])], ['Scope 1', 'Scope 2', 'Scope 3'])

    def test_scope_of_services_lists_every_scope_numbered_directly_under_the_part(self):
        headings = scope_headings(self.parts['SCOPE OF SERVICES'])
        self.assertEqual([name for name, _ in headings], ['Scope 1', 'Scope 2', 'Scope 3'])
        self.assertEqual({level for _, level in headings}, {2})   # 4.1, 4.2, 4.3 — not 4.0.1

    def test_scope_of_services_carries_the_tender_scope_not_the_cover_sheet(self):
        text = ' '.join(str(b.get('text') or '') + ' ' + ' '.join(b.get('items') or [])
                        for b in self.parts['SCOPE OF SERVICES'])
        self.assertIn('Survey the existing anode beds', text)
        self.assertIn('Design the new impressed current system', text)
        for cover_text in ('Issued for Tender', 'ORIGINATOR', 'TABLE OF CONTENTS', '.....'):
            self.assertNotIn(cover_text, text)

    def test_no_scope_is_reported_missing(self):
        self.assertNotIn('SCOPE_SECTION_MISSING', [f['code'] for f in self.outcome['findings']])


class CombinedTenderFileTests(SimpleTestCase):
    """One tender file holding the scope of work and, between its parts, the client's HSE rules:
    only the pages the tender analysis read as scope are the scope."""

    def test_only_the_scope_parts_of_a_combined_file_are_read(self):
        texts = {1: '1\nSCOPE OF WORK\nThe CONTRACTOR shall survey the cable routes.',
                 2: 'The CONTRACTOR shall update the single line diagrams.',
                 3: '1\nOBJECTIVE\nThe objective of this guideline is to set the minimum HSE rules.',
                 4: '2\nSCOPE OF WORK\nDetails of medical test required for each job task.',
                 5: '3\nSCOPE OF WORK\nThe CONTRACTOR shall prepare the cable schedule.'}
        source = {'source_path': 'Tender/Tender book.pdf',
                  'chunks': [{'location': f'page {page}', 'text': text} for page, text in texts.items()]}
        analysis = {'parts': [{'role': 'scope', 'source': 'Tender/Tender book.pdf', 'from': 1, 'to': 1},
                              {'role': 'scope', 'source': 'Tender/Tender book.pdf', 'from': 2, 'to': 2},
                              {'role': 'client_standard', 'source': 'Tender/Tender book.pdf', 'from': 3, 'to': 4},
                              {'role': 'scope', 'source': 'Tender/Tender book.pdf', 'from': 5, 'to': 5}]}
        documents = scope_documents([source], analysis)
        self.assertEqual([spans for *_, spans in documents], [[(1, 2), (5, 5)]])
        scope = tailored_packages([source], analysis, {})[0]['scope']
        read = ' '.join(item['text'] for subject in ('background', 'objectives', 'work', 'deliverables')
                        for item in scope[subject])
        self.assertIn('survey the cable routes', read)
        self.assertIn('prepare the cable schedule', read)
        self.assertNotIn('HSE rules', read)
        self.assertNotIn('medical test', read)


class MissingScopeTests(SimpleTestCase):
    def test_a_scope_left_out_of_a_scope_by_scope_part_is_reported(self):
        blocks = [{'type': 'part', 'text': 'OBJECTIVE'},
                  {'type': 'heading', 'level': 2, 'text': 'Scope 2: Flare flow metering'},
                  {'type': 'heading', 'level': 2, 'text': 'Scope 3: Laboratory upgrade'}]
        self.assertEqual(_scopes_missing(blocks, ['OBJECTIVE'], PACKAGES), [('OBJECTIVE', ['Scope 1'])])

    def test_a_scope_answered_by_a_pointer_or_a_whole_part_answer_is_not_missing(self):
        blocks = [{'type': 'part', 'text': 'OBJECTIVE'},
                  {'type': 'paragraph', 'text': 'For the scope 1: Tank bottom cathodic protection, see item 1.'},
                  {'type': 'heading', 'level': 2, 'text': 'Scope 2: Flare flow metering'},
                  {'type': 'heading', 'level': 2, 'text': 'Scope 3: Laboratory upgrade'},
                  {'type': 'part', 'text': 'INTRODUCTION'},
                  {'type': 'paragraph', 'text': 'Rejlers will deliver the outcomes below for NWP.'}]
        self.assertEqual(_scopes_missing(blocks, ['OBJECTIVE', 'INTRODUCTION'], PACKAGES), [])
