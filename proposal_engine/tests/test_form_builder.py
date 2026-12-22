"""Client forms rebuilt as text (synthetic, client-neutral wording) and short answers on dividers.

Run: python -m unittest proposal_engine.tests.test_form_builder   (from backend/)
"""
import unittest

from proposal_engine.form_builder import _flow, _join_blocks
from proposal_engine.submission_document import _short_answer


def para(text, **extra):
    return {'type': 'paragraph', 'text': text, **extra}


class FormPageRangeTests(unittest.TestCase):
    def test_numbered_form_includes_its_last_page_and_stops_before_next_attachment(self):
        import tempfile
        from pathlib import Path

        import pymupdf

        from proposal_engine.form_builder import read_forms

        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'tender.pdf'
            with pymupdf.open() as pdf:
                pdf.new_page().insert_text((60, 60), 'Tender instructions')
                for number in range(1, 18):
                    page = pdf.new_page()
                    page.insert_text((60, 40), f'Page {number} of 17')
                    if number == 1:
                        page.insert_text((60, 100), 'RESPONSE QUESTIONNAIRE')
                        page.insert_text((60, 140), 'Complete each applicable question on the following pages.\n' * 5)
                    page.insert_text((60, 280), f'Respond to question {number}.')
                pdf.new_page().insert_text((60, 100), 'Separate attachment')
                pdf.save(path)
            form, = read_forms(path, [('item', 'Response Questionnaire')])['item']
            self.assertEqual(form['pages'], [2, 18])
            text = ' '.join(block.get('text', '') for block in form['blocks'])
            self.assertIn('Respond to question 17.', text)
            self.assertNotIn('Separate attachment', text)


class FlowTests(unittest.TestCase):
    def test_numbered_item_starts_its_own_line(self):
        text = _flow('as referred to in (i) and (ii) above. ITEM 2 That the bidder returns all documents. ITEM 3:\nThe terms')
        self.assertIn('above.\nITEM 2\nThat the bidder', text)
        self.assertIn('documents.\nITEM 3:\nThe terms', text)

    def test_item_reference_inside_a_sentence_stays(self):
        text = _flow('The undertakings contained in ITEM 1 paragraphs (A) and (B) shall not apply:')
        self.assertEqual(text, 'The undertakings contained in ITEM 1 paragraphs (A) and (B) shall not apply:')

    def test_lettered_clause_after_semicolon_starts_a_line(self):
        self.assertEqual(_flow('for the said works; (B) reproduce any data'), 'for the said works;\n(B) reproduce any data')

    def test_bracketed_letter_line_keeps_its_break(self):
        self.assertEqual(_flow('The bidder shall not:\n(A) disclose'), 'The bidder shall not:\n(A) disclose')

    def test_bracketed_reference_continuing_a_sentence_is_joined(self):
        self.assertEqual(_flow('referred to in Item 1, paragraphs\n(B) (i) and (ii).'),
                         'referred to in Item 1, paragraphs (B) (i) and (ii).')

    def test_item_at_line_start_and_roman_clause(self):
        self.assertEqual(_flow('ITEM 2 That the bidder returns them.'), 'ITEM 2\nThat the bidder returns them.')
        self.assertEqual(_flow('from such date; II. If the data'), 'from such date;\nII. If the data')


class JoinBlocksTests(unittest.TestCase):
    def test_sentence_split_over_blocks_is_one_paragraph(self):
        out = _join_blocks([para('(A) disclose the fact that the works may be or have been'),
                            para('entrusted to the bidder.')])
        self.assertEqual([b['text'] for b in out], ['(A) disclose the fact that the works may be or have been '
                                                    'entrusted to the bidder.'])

    def test_finished_sentence_or_list_item_is_not_joined(self):
        out = _join_blocks([para('The bidder declares:'), para('i) placed at the disposal of the bidder'),
                            para('ii) which the bidder may acquire'), para('ends here.'), para('next sentence')])
        self.assertEqual(len(out), 4)
        self.assertEqual(out[2]['text'], 'ii) which the bidder may acquire ends here.')

    def test_field_and_label_values_are_not_joined(self):
        out = _join_blocks([para('Name: {{field:Name}}'), para('signature of the bidder'),
                            para('TO: Client', label_value=True), para('continued')])
        self.assertEqual(len(out), 4)

    def test_running_form_title_printed_once(self):
        out = _join_blocks([{'type': 'heading', 'text': 'SECRECY DECLARATION'}, para('Text.'),
                            {'type': 'heading', 'text': 'Secrecy  Declaration'}, para('More.')])
        self.assertEqual([b['type'] for b in out], ['heading', 'paragraph', 'paragraph'])


class ShortAnswerTests(unittest.TestCase):
    def test_generated_upload_is_tracked_but_client_wording_is_not_an_upload(self):
        from proposal_engine.rich_blocks import plain_to_rich
        from proposal_engine.submission_document import _upload_titles

        rich = plain_to_rich([{'type': 'paragraph', 'source': 'generated', 'text': 'Upload the inspection record'},
                              {'type': 'paragraph', 'source': 'client_form', 'text': 'Upload the declaration'}])
        self.assertEqual(list(_upload_titles(rich)), ['inspection record'])
        self.assertEqual(rich[0]['rich']['runs'][0]['t'], 'Upload Document: inspection record')
        self.assertEqual(rich[1]['type'], 'paragraph')

    def test_open_field_under_part_title_is_short(self):
        blocks = [{'type': 'part', 'text': 'Business Venture'}, para("[Insert Rejlers' response to item 3]")]
        self.assertEqual(_short_answer(blocks), "[Insert Rejlers' response to item 3]")

    def test_table_or_upload_line_is_not_short(self):
        self.assertIsNone(_short_answer([{'type': 'table', 'rows': []}, para('x')]))
        self.assertIsNone(_short_answer([para('Upload the signed form')]))
        self.assertIsNone(_short_answer([{'type': 'heading', 'text': 'Only a title'}]))


class FieldLabelTests(unittest.TestCase):
    def test_label_without_initials_or_trailing_joiners(self):
        from proposal_engine.form_builder import _label

        self.assertEqual(_label('Company Q.P.J.S.C. and '), 'Company')
        self.assertEqual(_label('an integral part of the '), 'integral part')
        self.assertEqual(_label('J.S.C. and '), 'details')
        self.assertEqual(_label('Name: '), 'Name')
        self.assertEqual(_label(''), '')


class RftLabelTests(unittest.TestCase):
    def test_reference_number_with_and_without_request_prefix(self):
        from proposal_engine.client_content import RFT_LABEL

        cases = {'RFT Number: RFT2001': 'RFT2001', 'Tender No: RFQ # A12-34-567': 'A12-34-567',
                 'RFT No: 1234567890': '1234567890', 'Tender No: RFQ A12-34-567': 'A12-34-567'}
        for text, number in cases.items():
            self.assertEqual(RFT_LABEL.search(text).group(1), number, text)


class DateFieldTests(unittest.TestCase):
    def test_effective_dates_are_not_the_proposal_issue_date(self):
        from proposal_engine.form_builder import _label

        self.assertEqual(_label('This Agreement takes effect from '), 'effective date')
        self.assertEqual(_label('This Appendix is effective as of '), 'effective date')
        self.assertEqual(_label('Date: '), 'date')
        # another document's date is not the proposal's
        self.assertNotEqual(_label('the Agreement No. 12 dated '), 'date')

    def test_date_signature_and_stamp_fill_every_build(self):
        from proposal_engine.submission_document import build_fills

        config = {'submission_fields': {'signature': '[Insert CEO signature]', 'stamp': '[Insert company stamp]',
                                        'issue_date': '[Insert date]'}}
        import tempfile
        from pathlib import Path

        from PIL import Image

        with tempfile.TemporaryDirectory() as folder:
            signature, stamp = Path(folder) / 's.png', Path(folder) / 't.png'
            Image.new('RGB', (300, 90), 'blue').save(signature)
            Image.new('RGB', (200, 200), 'red').save(stamp)
            texts, pictures, on = build_fills(config, {'issue_stage': 'draft', 'date': '01 March 2030',
                                                       'signature_image': str(signature), 'stamp_image': str(stamp)})
            self.assertEqual(texts, {'[Insert date]': '01 March 2030'})
            self.assertEqual(set(pictures), {'[Insert CEO signature]', '[Insert company stamp]'})
            # switch OFF: the same boxes, empty; the page keeps its layout and prints no instruction
            _, _, off = build_fills(config, {'issue_stage': 'draft', 'signature_image': None, 'stamp_image': None,
                                             'signing_off': True})
            for field in on:
                with Image.open(on[field][0]) as filled, Image.open(off[field][0]) as empty:
                    self.assertEqual((filled.size, on[field][1]), (empty.size, off[field][1]))
                    self.assertIsNotNone(filled.getbbox())
                    self.assertIsNone(empty.getbbox())   # fully transparent
        texts, pictures, _ = build_fills(config, {'issue_stage': 'draft', 'date': '01 March 2030'})
        self.assertEqual(pictures, ())   # a build without the signing switch leaves the fields alone


class PlainFillTests(unittest.TestCase):
    def test_texts_fill_and_picture_fields_are_marked(self):
        from proposal_engine.authored import PICTURE_MARK, fill_plain_blocks

        blocks = [para('Date: [Insert date]'),
                  {'type': 'table', 'columns': ['Signed', 'Date'], 'rows': [['[Insert CEO signature]', '[Insert date]']]}]
        filled, marks = fill_plain_blocks(blocks, {'[Insert date]': '01 March 2030'},
                                          {'[Insert CEO signature]': ('s.png', 3.6)})
        self.assertEqual(filled[0]['text'], 'Date: 01 March 2030')
        self.assertEqual(filled[1]['rows'], [[PICTURE_MARK.format(0), '01 March 2030']])
        self.assertEqual(marks, {PICTURE_MARK.format(0): '[Insert CEO signature]'})
        self.assertEqual(blocks[0]['text'], 'Date: [Insert date]')   # the stored blocks keep their fields

    def test_picture_replaces_its_field_in_the_word_file(self):
        import tempfile
        from pathlib import Path

        from docx import Document
        from PIL import Image

        from proposal_engine.authored import place_field_pictures

        with tempfile.TemporaryDirectory() as folder:
            image, path = Path(folder) / 'sign.png', Path(folder) / 'form.docx'
            Image.new('RGB', (40, 20), 'blue').save(image)
            document = Document()
            document.add_paragraph('Signed: [Insert CEO signature] Date: [Insert date]')
            document.save(path)
            place_field_pictures(path, {'[Insert CEO signature]': (str(image), 3.6)}, texts={'[Insert date]': '01 March 2030'})
            result = Document(path)
            self.assertEqual(result.paragraphs[0].text, 'Signed:  Date: 01 March 2030')
            self.assertEqual(len(result.inline_shapes), 1)


class SigningGapTests(unittest.TestCase):
    CONFIG = {'company': {'signatory': 'Mr. A Person'},
              'submission_fields': {'signature': '[Insert CEO signature]', 'stamp': '[Insert company stamp]'}}

    def letter(self):
        from docx import Document

        document = Document()
        document.add_paragraph('Dear Sir,')
        document.add_paragraph('').add_run().add_break()   # a template line holding a break
        document.add_paragraph('Body text.')
        document.add_paragraph('')
        closing = document.add_paragraph()
        run = closing.add_run()
        run.add_break()
        run.add_text('Yours sincerely,')
        run.add_break()
        run.add_break()
        run.add_text('Mr. A Person')
        return document

    def test_open_fields_keep_the_template_gaps(self):
        from proposal_engine.authored import _signing_fields, _single_blank_lines

        document = self.letter()
        _single_blank_lines(document)
        _signing_fields(document, self.CONFIG)
        self.assertEqual(document.paragraphs[1].text, '\n')
        self.assertEqual(document.paragraphs[-1].text,
                         '\nYours sincerely,\n\n[Insert CEO signature]   [Insert company stamp]\nMr. A Person')

    def test_signing_boxes_take_the_gap_so_the_letter_keeps_its_page(self):
        from proposal_engine.authored import _signing_fields, _single_blank_lines

        document = self.letter()
        _single_blank_lines(document, True)
        _signing_fields(document, self.CONFIG, True)
        self.assertEqual(document.paragraphs[1].text, '')
        self.assertEqual(document.paragraphs[-1].text,
                         'Yours sincerely,\n[Insert CEO signature]   [Insert company stamp]\nMr. A Person')


def acknowledgement_page():
    """A synthetic acknowledgement form drawn like a client's PDF: a centred underlined title, label
    lines printed as label + ": value" pieces, drawn tick boxes, ruled answer lines and a signing grid
    whose cells hold the labels (wording invented)."""
    import pymupdf

    pdf = pymupdf.open()
    page = pdf.new_page(width=612, height=792)
    page.insert_text((240, 70), 'FORM OF RECEIPT', fontname='hebo', fontsize=11)
    page.draw_rect(pymupdf.Rect(240, 72, 342, 73), color=None, fill=(0, 0, 0))
    for y, label, value in ((100, 'TO', ':   NORTHWIND COMPANY'), (120, 'TENDER NO.', ': T-100')):
        page.insert_text((92, y), label, fontname='hebo', fontsize=11)
        page.insert_text((178, y), value, fontname='hebo', fontsize=11)
    page.insert_text((92, 148), 'TITLE', fontname='hebo', fontsize=11)
    page.insert_text((178, 148), ':', fontname='hebo', fontsize=11)
    page.insert_text((192, 144), 'Supply of Drafting Services for', fontname='hebo', fontsize=11)
    page.insert_text((192, 157), 'the Port Town Plant', fontname='hebo', fontsize=11)
    page.insert_text((92, 180), 'ATTENTION', fontname='hebo', fontsize=11)
    page.insert_text((178, 180), ': Contracts Lead', fontname='hebo', fontsize=11)
    page.insert_text((86, 215), 'We confirm receipt of the documents (tick one):', fontname='helv', fontsize=11)
    for y, text in ((250, 'The documents are complete and we will bid.'),
                    (280, 'The documents are incomplete and we request the following:'),
                    (390, 'We decline to bid.')):
        page.draw_rect(pymupdf.Rect(85, y - 11, 99, y + 3), color=(0, 0, 0), fill=(1, 1, 1), width=0.75)
        page.insert_text((109, y), text, fontname='helv', fontsize=11)
    for y in (300, 322, 344, 366):
        page.draw_line((113, y), (495, y), color=(0, 0, 0), width=0.25)
    page.draw_line((77, 420), (502, 420), color=(0, 0, 0), width=2.25)
    # signing grid: Signature | Date, Name | Title, Address (tall) | Telephone over Fax, Email
    for y, x0, x1 in ((440, 150, 560), (470, 150, 560), (500, 150, 560), (540, 430, 560), (580, 150, 560)):
        page.draw_rect(pymupdf.Rect(x0, y, x1, y + 0.5), color=None, fill=(0, 0, 0))
    for x, y, label in ((92, 458, 'Signature'), (360, 458, 'Date'), (92, 488, 'Name'), (360, 488, 'Title'),
                        (92, 545, 'Address'), (370, 520, 'Telephone'), (370, 560, 'Fax number'), (92, 595, 'Email')):
        page.insert_text((x, y), label, fontname='helv', fontsize=11)
    return pdf


class QuestionnaireTests(unittest.TestCase):
    def test_sparse_continuation_retains_questions_and_only_physical_answer_boxes(self):
        import pymupdf
        from proposal_engine.form_builder import extract

        with pymupdf.open() as pdf:
            for number in (1, 2):
                page = pdf.new_page()
                for x in (50, 310, 370, 430, 490):
                    page.draw_line((x, 80), (x, 200))
                for y in range(80 if number == 1 else 110, 201, 30):
                    page.draw_line((50, y), (490, y))
                for index in range(4):
                    page.insert_text((55, 99 + index * 30), f'Inspection {number}-{index}:', fontsize=9)
            blocks = extract(pdf, 1, 2)
        self.assertEqual([row[0] for b in blocks for row in b['rows']],
                         [f'Inspection {number}-{index}:' for number in (1, 2) for index in range(4)])
        self.assertEqual(sum(b['open_cells'] for b in blocks), 24)


class FormLayoutTests(unittest.TestCase):
    def setUp(self):
        from proposal_engine.form_builder import extract

        pdf = acknowledgement_page()
        self.blocks = extract(pdf, 1, 1)
        pdf.close()

    def test_title_keeps_its_centred_underlined_layout(self):
        self.assertEqual(self.blocks[0], {'type': 'heading', 'text': 'FORM OF RECEIPT', 'align': 'center',
                                          'underline': True})

    def test_label_lines_are_a_two_column_table_with_bold_labels(self):
        table = self.blocks[1]
        self.assertEqual((table['type'], table['header'], table['columns']), ('table', False, ['', '']))
        self.assertEqual(table['rows'], [['TO', 'NORTHWIND COMPANY'], ['TENDER NO.', 'T-100'],
                                         ['TITLE', 'Supply of Drafting Services for the Port Town Plant'],
                                         ['ATTENTION', 'Contracts Lead']])
        self.assertEqual(table['cell_runs']['3:0'], [{'text': 'ATTENTION', 'bold': True}])

    def test_drawn_tick_boxes_and_answer_lines(self):
        texts = [block.get('text') for block in self.blocks if block['type'] == 'paragraph']
        self.assertEqual(texts, ['We confirm receipt of the documents (tick one):',
                                 '☐ The documents are complete and we will bid.',
                                 '☐ The documents are incomplete and we request the following:',
                                 '\n'.join(['_' * 60] * 4), '☐ We decline to bid.'])   # every line the client drew

    def test_signing_labels_follow_the_grid_rows(self):
        table = self.blocks[-1]
        self.assertTrue(table.get('signing'))
        # two labels side by side, as the client's boxes stand; Address is one tall box beside two
        self.assertEqual([[row[0], row[2]] for row in table['rows']],
                         [['Signature', 'Date'], ['Name', 'Title'], ['Address', 'Telephone'], ['', 'Fax number'], ['Email', '']])
        self.assertEqual(table['cell_layout'][2][0], {'down': 2})
        self.assertEqual(table['rows'][0][1], '{{field:Signature}}')

    def test_symbol_glyphs_box_or_bullet(self):
        from proposal_engine.form_builder import _form_layout, _symbols

        self.assertEqual(_symbols({'text': ' Yes', 'font': 'Wingdings-Regular'}), '☐ Yes')
        self.assertEqual(_symbols({'text': '', 'font': 'Wingdings-Regular'}), '•')
        self.assertEqual(_symbols({'text': '', 'font': 'ABCDEF+Wingdings2'}), '☐')
        out = _form_layout([para('• Return the form.\n• Give a full address.')])
        self.assertEqual(out, [{'type': 'bullets', 'items': ['Return the form.', 'Give a full address.']}])

    def test_single_label_line_stays_a_paragraph(self):
        from proposal_engine.form_builder import _form_layout

        out = _form_layout([para('TO: Northwind', label_value=True), para('Text.')])
        self.assertEqual([block['type'] for block in out], ['paragraph', 'paragraph'])


class FormRenderTests(unittest.TestCase):
    def test_form_title_centred_underlined_and_signing_rows_kept_together(self):
        from proposal_engine.rich_blocks import plain_to_rich

        title, table = plain_to_rich([
            {'type': 'heading', 'level': 3, 'text': 'FORM OF RECEIPT', 'keep_case': True, 'align': 'center',
             'underline': True},
            {'type': 'table', 'columns': ['', ''], 'header': False, 'keep_rows': True,
             'rows': [['Name', 'A Person'], ['Date', '[Insert date]']], 'cell_runs': {'0:0': [{'bold': True}]}}])
        self.assertIn('<w:jc w:val="center"/>', title['rich']['ppr'])
        self.assertNotIn('pStyle', title['rich']['ppr'])
        self.assertIn('<w:u w:val="single"/>', title['rich']['runs'][0]['rpr'])
        rows = table['rich']['rows']
        self.assertTrue(all('cantSplit' in row['trpr'] for row in rows))
        self.assertIn('keepNext', rows[0]['cells'][0]['blocks'][0]['rich']['ppr'])
        self.assertIsNone(rows[1]['cells'][0]['blocks'][0]['rich']['ppr'])   # the last row ends the block
        self.assertIn('<w:b/>', rows[0]['cells'][0]['blocks'][0]['rich']['runs'][0]['rpr'])


class ClauseLayoutTests(unittest.TestCase):
    """A form paragraph prints one paragraph per clause, on the guide's hanging indents (wording invented)."""

    def clauses(self, text):
        from proposal_engine.form_builder import _clauses

        return _clauses(para(text))

    def test_numbered_clauses_are_separate_paragraphs_on_a_hanging_indent(self):
        out = self.clauses('2.1 The Receiving Party shall keep it.\n2.2 It shall not copy it.')
        self.assertEqual([block['text'] for block in out],
                         ['2.1\tThe Receiving Party shall keep it.', '2.2\tIt shall not copy it.'])
        self.assertTrue(all(block['indent'] == {'left': 43, 'first': -43} for block in out))

    def test_sub_clauses_split_after_semicolon_or_and(self):
        out = self.clauses('The duties are:\ni. keep it secret;\nii. return it; or iii. destroy it.')
        self.assertEqual([block['text'] for block in out],
                         ['The duties are:', 'i.\tkeep it secret;', 'ii.\treturn it; or', 'iii.\tdestroy it.'])
        self.assertNotIn('indent', out[0])
        self.assertEqual(out[1]['indent'], {'left': 43, 'first': -21.2})

    def test_form_sub_titles_become_headings(self):
        self.assertEqual(self.clauses('3. Exceptions\nThe duties do not apply to public data.'),
                         [{'type': 'heading', 'text': '3. Exceptions'},
                          {'type': 'paragraph', 'text': 'The duties do not apply to public data.'}])
        self.assertEqual(self.clauses('ITEM 1:\nThe Bidder confirms the terms.')[0],
                         {'type': 'heading', 'text': 'ITEM 1:'})
        self.assertEqual(self.clauses('ANNEX 2 MINIMUM SAFE TERMS\nThe terms below apply.')[0],
                         {'type': 'heading', 'text': 'ANNEX 2 MINIMUM SAFE TERMS'})
        self.assertEqual(self.clauses('MUTUAL SECRECY TERMS This Agreement takes effect on signing.'),
                         [{'type': 'heading', 'text': 'MUTUAL SECRECY TERMS'},
                          {'type': 'paragraph', 'text': 'This Agreement takes effect on signing.'}])

    def test_bullet_lines_and_layout(self):
        from proposal_engine.form_builder import _form_layout

        out = _form_layout([para('1. The Bidder shall sign.\n(a) first item\n• a bullet line')])
        self.assertEqual([(block['text'], block['indent']) for block in out],
                         [('1.\tThe Bidder shall sign.', {'left': 43, 'first': -43}),
                          ('(a)\tfirst item', {'left': 43, 'first': -21.2}),
                          ('•\ta bullet line', {'left': 43, 'first': -18})])

    def test_flow_keeps_references_and_lead_words_joined(self):
        self.assertEqual(_flow('as set out in Clause\n1 of this Appendix and the rest.'),
                         'as set out in Clause 1 of this Appendix and the rest.')
        self.assertEqual(_flow('WHEREAS,\nthe Parties wish to agree.'), 'WHEREAS, the Parties wish to agree.')
        self.assertEqual(_flow('The terms apply. 4. Rights The Party keeps all rights.'),
                         'The terms apply.\n4. Rights The Party keeps all rights.')

    def test_blanks_named_after_the_document_or_party(self):
        from proposal_engine.form_builder import mark_fields

        self.assertEqual(mark_fields('______________ will be referred to as "Processor".'),
                         '{{field:company name}} will be referred to as "Processor".')
        self.assertEqual(mark_fields('the ______ No. ______ dated ______ ("Main Agreement") between'),
                         'the {{field:Main Agreement name}} No. {{field:Main Agreement number}} dated '
                         '{{field:Main Agreement date}} ("Main Agreement") between')

    def test_two_column_page_reads_left_column_then_right(self):
        import pymupdf

        from proposal_engine.form_builder import extract

        pdf = pymupdf.open()
        page = pdf.new_page(width=612, height=792)
        page.insert_text((60, 60), 'MUTUAL SECRECY TERMS', fontname='hebo', fontsize=11)
        for i in range(1, 9):
            top = 30 + i * 60
            page.insert_textbox(pymupdf.Rect(50, top, 295, top + 55),
                                'L%d left column sentence about keeping the shared data safe.' % i,
                                fontname='helv', fontsize=10)
            page.insert_textbox(pymupdf.Rect(317, top, 562, top + 55),
                                'R%d right column sentence about returning the shared data.' % i,
                                fontname='helv', fontsize=10)
        blocks = extract(pdf, 1, 1)
        pdf.close()
        self.assertEqual(blocks[0]['text'], 'MUTUAL SECRECY TERMS')
        self.assertEqual([block['text'][:2] for block in blocks[1:]],
                         ['L%d' % i for i in range(1, 9)] + ['R%d' % i for i in range(1, 9)])


class BodyLayoutTests(unittest.TestCase):
    """Body text follows the layout guide: justified, 6 pt before and after, bullets at 43 pt."""

    def test_written_lines_are_paragraphs_and_reviewer_breaks_stay(self):
        from proposal_engine.rich_blocks import plain_to_rich

        out = plain_to_rich([
            {'type': 'paragraph', 'text': 'One.\nTwo.', 'source': 'generated'},
            {'type': 'paragraph', 'text': 'Kept\nbreak'},
            {'type': 'paragraph', 'text': '1.\tClause', 'source': 'client_form', 'indent': {'left': 43, 'first': -43}},
            {'type': 'bullets', 'text': 'Lead in:', 'items': ['First']}])
        self.assertEqual([block['text'] for block in out], ['One.', 'Two.', 'Kept\nbreak', '1.\tClause', 'Lead in:',
                                                             'First'])
        # 12 pt after each; 6 pt before only the first (after a heading, a table or the page start)
        self.assertIn('<w:spacing w:before="120" w:after="240"/>', out[0]['rich']['ppr'])
        for block in out[1:]:
            self.assertIn('<w:spacing w:before="0" w:after="240"/>', block['rich']['ppr'])
        for block in out:
            self.assertIn('<w:jc w:val="both"/>', block['rich']['ppr'])
        self.assertIn('<w:ind w:left="860" w:hanging="860"/>', out[3]['rich']['ppr'])
        self.assertIn('<w:ind w:left="862" w:hanging="360"/>', out[5]['rich']['ppr'])
        self.assertIn('<w:contextualSpacing w:val="0"/>', out[5]['rich']['ppr'])

    def test_word_master_bullets_and_written_lines(self):
        from docx import Document
        from docx.enum.text import WD_ALIGN_PARAGRAPH

        from proposal_engine.authored import write_blocks

        document = Document()
        write_blocks(document, [
            {'type': 'paragraph', 'text': 'One.\nTwo.', 'source': 'generated'},
            {'type': 'bullets', 'items': ['First', 'Deeper'], 'levels': [0, 1]}], numbered=False)
        one, two, first, deeper = document.paragraphs[:4]
        self.assertEqual((one.text, two.text), ('One.', 'Two.'))
        self.assertEqual((first.text, deeper.text), ('•\tFirst', 'o\tDeeper'))
        layout = first.paragraph_format
        self.assertEqual((layout.left_indent.pt, layout.first_line_indent.pt), (43, -18))
        self.assertEqual(deeper.paragraph_format.left_indent.pt, 54)
        self.assertEqual(first.alignment, WD_ALIGN_PARAGRAPH.JUSTIFY)
        spacing = [(p.paragraph_format.space_before.pt, p.paragraph_format.space_after.pt) for p in (one, two, first)]
        self.assertEqual(spacing, [(6, 12), (0, 12), (0, 12)])

    def test_text_after_a_heading_or_table_keeps_space_before(self):
        from proposal_engine.rich_blocks import plain_to_rich

        out = plain_to_rich([
            {'type': 'heading', 'level': 2, 'text': 'Scope'},
            {'type': 'paragraph', 'text': 'After the heading.', 'source': 'generated'},
            {'type': 'table', 'columns': ['A', 'B'], 'rows': [['1', '2']]},
            {'type': 'paragraph', 'text': 'After the table.', 'source': 'generated'}])
        self.assertIn('w:before="120"', out[1]['rich']['ppr'])
        self.assertIn('w:before="120"', out[3]['rich']['ppr'])


class DefinitionLayoutTests(unittest.TestCase):
    """Bold terms printed beside their meanings, and a bold clause title over its text (wording invented)."""

    def test_terms_beside_meanings_are_a_definitions_table(self):
        import pymupdf

        from proposal_engine.form_builder import extract

        pdf = pymupdf.open()
        page = pdf.new_page(width=595, height=842)
        page.insert_text((60, 90), 'SHARED DATA TERMS', fontname='hebo', fontsize=10)
        page.insert_text((60, 120), 'Definitions', fontname='hebo', fontsize=9)
        rows = ((140, ('Approved', 'Person'), ('Any officer or agent of a Party', 'or of its group.')),
                (175, ('Shared', 'Data'), ('All data a Party receives under', 'these terms.')),
                (210, ('Purpose',), ('______________________________',)))
        for y, term, meaning in rows:
            for offset, line in enumerate(term):
                page.insert_text((60, y + offset * 9), line, fontname='hebo', fontsize=9)
            for offset, line in enumerate(meaning):
                page.insert_text((120, y + offset * 9), line, fontname='helv', fontsize=9)
        page.insert_text((60, 245), '1. Disclosure', fontname='hebo', fontsize=9)
        page.insert_text((60, 254), 'All shared data stays the property of the Party that shares it.', fontname='helv',
                         fontsize=9)
        blocks = extract(pdf, 1, 1)
        pdf.close()
        table = next(block for block in blocks if block['type'] == 'table')
        self.assertEqual(table['rows'], [['Approved Person', 'Any officer or agent of a Party or of its group.'],
                                         ['Shared Data', 'All data a Party receives under these terms.'],
                                         ['Purpose', '{{field:Purpose}}']])
        self.assertEqual((table['columns'], table['column_shares']), ([], [25, 75]))
        self.assertEqual(table['cell_runs']['0:0'], [{'text': 'Approved Person', 'bold': True}])
        texts = [(block['type'], block.get('text')) for block in blocks if block['type'] != 'table']
        self.assertIn(('heading', 'Definitions'), texts)
        self.assertIn(('heading', '1. Disclosure'), texts)
        self.assertIn(('paragraph', 'All shared data stays the property of the Party that shares it.'), texts)

    def test_submission_tables_use_column_shares_and_bold_cells(self):
        from proposal_engine.rich_blocks import plain_to_rich

        table = plain_to_rich([{'type': 'table', 'columns': [], 'rows': [['Term', 'means a thing;']],
                                'column_shares': [25, 75], 'cell_runs': {'0:0': [{'text': 'Term', 'bold': True}]}}])[0]
        self.assertEqual(table['rich']['grid'], [2410, 7228])
        cells = table['rich']['rows'][0]['cells']
        self.assertIn('<w:b/>', cells[0]['blocks'][0]['rich']['runs'][0]['rpr'])
        self.assertIsNone(cells[1]['blocks'][0]['rich']['runs'][0]['rpr'])


class FormTableHeaderTests(unittest.TestCase):
    def test_first_row_is_a_header_only_when_it_holds_titles(self):
        from proposal_engine.form_builder import _header_row

        self.assertTrue(_header_row(['No.', 'Description', 'Unit', 'Quantity']))
        self.assertFalse(_header_row(['“Applicable Law”', 'shall mean the data privacy law of the state and other '
                                                         'relevant regulations;']))
        self.assertFalse(_header_row(['Authorised Users', 'has the meaning defined in Section 2.4.1 below;']))
        self.assertFalse(_header_row(['', '']))

    def test_a_table_without_header_prints_no_bold_or_blank_first_row(self):
        from docx import Document

        from proposal_engine.authored import write_blocks
        from proposal_engine.rich_blocks import plain_to_rich

        block = {'type': 'table', 'columns': [], 'rows': [['Term', 'means a thing;'], ['Other', 'means another;']],
                 'source': 'client_form', 'keep_rows': True}
        rows = plain_to_rich([block])[0]['rich']['rows']
        self.assertEqual(len(rows), 2)
        self.assertFalse(any('<w:b/>' in (cell['blocks'][0]['rich']['runs'][0]['rpr'] or '')
                             for row in rows for cell in row['cells']))
        document = Document()
        write_blocks(document, [block], numbered=False)
        self.assertEqual([[cell.text for cell in row.cells] for row in document.tables[0].rows],
                         [['Term', 'means a thing;'], ['Other', 'means another;']])


if __name__ == '__main__':
    unittest.main()
