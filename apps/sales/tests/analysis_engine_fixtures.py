"""Synthetic tender fixtures for the analysis engine.

They copy the *structure* of documents met in real tenders (portal questionnaires with a
drop-down list sheet, forwarded mail chains, PDFs with running headers and trailing clause
numbers, terms and conditions with liability clauses) using invented text only. Real client
documents are never committed: they belong in the git-ignored tests/corpus_local/ folder.
"""
from email.message import EmailMessage
from io import BytesIO
import zipfile

# Invented names. The no-tender-specifics test checks that none of them appears in engine code.
CLIENT = 'Northwind Basin Utilities'
CLIENT_DOMAIN = 'northwind-basin.example'
BIDDER_DOMAIN = 'bidder.example'
REFERENCE = 'NBU-RFX-7731'
FIXTURE_TERMS = (CLIENT, CLIENT_DOMAIN, REFERENCE, 'Lagoon Pumping Station', 'Harbour Ring Main')


_EXTENSION_VALIDATION = (
    '<extLst><ext uri="{CCE6A557-97BC-4b89-ADB6-D9C93CAAB3DF}" '
    'xmlns:x14="http://schemas.microsoft.com/office/spreadsheetml/2009/9/main">'
    '<x14:dataValidations count="1" xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main">'
    '<x14:dataValidation type="list"><x14:formula1><xm:f>Lists!$A$1:$A$2</xm:f></x14:formula1>'
    '<xm:sqref>C6:C7</xm:sqref></x14:dataValidation></x14:dataValidations></ext></extLst>')


def questionnaire_xlsx(hidden_sheet=True, validation='standard', wide_list=False):
    """A portal questionnaire: numbered questions, an empty answer column, a Yes/No list sheet.

    validation='extension' writes the drop-down as a validation extension (as some portals
    do); wide_list=True gives the list sheet extra columns, so only the validation marks it.
    """
    import re

    from openpyxl import Workbook
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    sheet = book.active
    sheet.title = 'Questions'
    sheet.append([f'{REFERENCE} Expression of Interest'])
    sheet.append([])
    sheet.append(['S/N', 'Question', 'Answer'])
    sheet.append(['', 'Select a value from the drop-down for each question.', ''])
    sheet.append(['1', 'General'])
    sheet.append(['1.1', 'Do you intend to submit a proposal?', ''])
    sheet.append(['1.2', 'Confirm the name of your contact person', ''])
    lists = book.create_sheet('Lists')
    lists.append(['Yes', 'Y', 'Selected when the bidder will take part'] if wide_list else ['Yes'])
    lists.append(['No', 'N', 'Selected when the bidder declines'] if wide_list else ['No'])
    if wide_list:
        lists.append(['Code', 'Short', 'Meaning'])
    if validation == 'standard':
        rule = DataValidation(type='list', formula1='=Lists!$A$1:$A$2')
        sheet.add_data_validation(rule)
        rule.add('C6:C7')
    if hidden_sheet:
        calc = book.create_sheet('Calc')
        calc.append(['Internal score', 0])
        calc.sheet_state = 'hidden'
    buffer = BytesIO()
    book.save(buffer)
    if validation != 'extension':
        return buffer.getvalue()
    source, rebuilt = zipfile.ZipFile(BytesIO(buffer.getvalue())), BytesIO()
    with zipfile.ZipFile(rebuilt, 'w') as archive:
        for item in source.infolist():
            content = source.read(item)
            if item.filename == 'xl/worksheets/sheet1.xml':
                content = re.sub(r'</worksheet>\s*$', _EXTENSION_VALIDATION + '</worksheet>',
                                 content.decode('utf-8')).encode('utf-8')
            archive.writestr(item, content)
    return rebuilt.getvalue()


def running_header_pdf(pages=4):
    """A scope PDF with a running header and footer on every page and trailing clause numbers."""
    import pymupdf

    document = pymupdf.open()
    for number in range(1, pages + 1):
        page = document.new_page()
        page.insert_text((72, 40), f'{CLIENT} - Scope of Work - Page {number} of {pages}', fontsize=9)
        body = [f'Section {number}: Pumping works',
                f'Inspect the {"Lagoon Pumping Station" if number % 2 else "Harbour Ring Main"} assets {number}.1',
                f'Report findings within ten working days {number}.2',
                'The contractor shall provide quality assur-',
                'ance records for each visit.']
        for line, text in enumerate(body):
            page.insert_text((72, 100 + line * 18), text, fontsize=11)
        page.insert_text((72, 800), f'Document {REFERENCE} Rev 2', fontsize=8)
    data = document.tobytes()
    document.close()
    return data


def table_pdf():
    """One page with a ruled rate table under a paragraph."""
    import pymupdf

    document = pymupdf.open()
    page = document.new_page()
    page.insert_text((72, 80), 'Schedule of rates for inspection personnel.', fontsize=11)
    rows = (('Role', 'Day rate'), ('Engineer', '100'), ('Inspector', '80'))
    left, top, width, height = 72, 120, 160, 24
    for row, values in enumerate(rows):
        for column, value in enumerate(values):
            x, y = left + column * width, top + row * height
            page.draw_rect((x, y, x + width, y + height), color=(0, 0, 0), width=0.8)
            page.insert_text((x + 6, y + 16), value, fontsize=10)
    data = document.tobytes()
    document.close()
    return data


def terms_docx():
    """Terms and conditions with liability and liquidated damages clauses and a schedule table."""
    from docx import Document

    document = Document()
    document.add_heading('General Conditions of Contract', level=1)
    document.add_paragraph('12. Limitation of Liability')
    document.add_paragraph("12.1 The Contractor's total liability shall not exceed the Contract Price.")
    document.add_paragraph('13. Liquidated Damages')
    document.add_paragraph('13.1 Delay damages apply at 0.5% of the Contract Price per week, capped at 10%.')
    table = document.add_table(rows=3, cols=2)
    for row, values in zip(table.rows, (('Item', 'Value'), ('Retention', '5%'), ('Warranty', '24 months'))):
        for cell, value in zip(row.cells, values):
            cell.text = value
    buffer = BytesIO()
    document.save(buffer)
    return buffer.getvalue()


FORWARDED_BODY = f"""You don't often get email from tenders@{CLIENT_DOMAIN}. Learn why this is important
Team, please review the request below. Our internal target is 25.11.2026.

Regards,
Sales Coordinator
+00 000 0000

From: Procurement Desk <tenders@{CLIENT_DOMAIN}>

Sent: Monday, November 16, 2026 9:15 AM

To: sales@{BIDDER_DOMAIN}; estimating@{BIDDER_DOMAIN};
proposals@{BIDDER_DOMAIN}
Subject: {REFERENCE} Invitation to submit an Expression of Interest

Dear Bidder,
You are invited to respond to {REFERENCE} for the inspection of pumping assets in the UAE.
Submission is due by 29.11.2026 at 10 PM GST.
https://eur01.safelinks.protection.outlook.com/?url=https%3A%2F%2Fportal.example%2Fevent

Best regards,
Procurement Desk
{CLIENT}

Disclaimer: this message and any attachments are confidential and intended only for the addressee.
"""


def forwarded_eml(with_attachment=True):
    """A forwarded mail chain (.eml) with Outlook-style headers, a safe link and an attachment."""
    message = EmailMessage()
    message['From'] = f'Sales Coordinator <coordinator@{BIDDER_DOMAIN}>'
    message['To'] = f'bid-team@{BIDDER_DOMAIN}'
    message['Subject'] = f'FW: {REFERENCE} Invitation to submit an Expression of Interest'
    message['Date'] = 'Tue, 17 Nov 2026 08:00:00 +0400'
    message.set_content(FORWARDED_BODY)
    if with_attachment:
        message.add_attachment(questionnaire_xlsx(), maintype='application',
                               subtype='vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                               filename='questionnaire.xlsx')
    return message.as_bytes()


def tender_zip():
    """A downloaded tender pack, including an unsafe member path that must never be read."""
    buffer = BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        archive.writestr('pack/scope.pdf', running_header_pdf())
        archive.writestr('pack/terms.docx', terms_docx())
        archive.writestr('../outside.txt', 'must not be read')
        archive.writestr('__MACOSX/._scope.pdf', 'system file')
    return buffer.getvalue()
