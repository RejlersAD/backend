"""One payslip as a PDF. Shows the stored figures; nothing is recalculated."""
from io import BytesIO
from xml.sax.saxutils import escape

from ..catalog import LineItemKind
from ..config import CURRENCY
from .excel_export import _period_label


def _rows(slip):
    """(earnings, deductions) as [(label, amount)]; each side adds up to its stored total."""
    earnings = [(label, amount) for label, amount in (
        ('Basic salary', slip.basic), ('Housing allowance', slip.housing),
        ('Transportation allowance', slip.transport), ('Home leave allowance', slip.home_leave)) if amount]
    deductions = []
    for item in slip.line_items.all():
        # "[Final leave 2026-12-15] ..." starts with a tag that only payroll needs
        detail = item.description.split(']', 1)[-1].strip() if item.description.startswith('[') else item.description
        label = f'{item.label}: {detail}' if detail and detail != item.label else item.label
        (earnings if item.kind == LineItemKind.EARNING else deductions).append((label, item.amount))
    # Unpaid leave is part of the stored total but has no line of its own.
    rest = slip.total_deductions - sum(amount for _, amount in deductions)
    if rest:
        days = f' ({slip.unpaid_leave_days:g} days)' if slip.unpaid_leave_days else ''
        deductions.insert(0, (f'Unpaid leave{days}' if slip.unpaid_leave_days else 'Other deductions', rest))
    return earnings, deductions


def export_payslip_pdf(slip) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    line, ink, width = colors.HexColor('#cbd5e1'), colors.HexColor('#0f172a'), 174 * mm

    def text(value, style='BodyText'):
        return Paragraph(escape(str(value)), styles[style])

    def money(value):
        return f'{value:,.2f}'

    joined = slip.snapshot_joining_date
    facts = Table([
        [text('Name'), text(slip.snapshot_full_name), text('Employee no.'), text(slip.employee.employee_no)],
        [text('Title'), text(slip.snapshot_designation or '-'), text('Joining date'),
         text(f'{joined:%d %b %Y}' if joined else '-')],
    ], colWidths=[22 * mm, 72 * mm, 32 * mm, 48 * mm])
    facts.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LINEBELOW', (0, 0), (-1, -1), 0.5, line)]))
    story = [text('Payslip', 'Title'), text(f'{_period_label(slip.run)}, amounts in {CURRENCY}'), Spacer(1, 5 * mm), facts]

    for title, rows, total in zip(('Earnings', 'Deductions'), _rows(slip), (slip.gross_earnings, slip.total_deductions)):
        table = Table([[title, 'Amount'], *([text(label), money(amount)] for label, amount in rows),
                       [f'Total {title.lower()}', money(total)]], colWidths=[width - 38 * mm, 38 * mm], repeatRows=1)
        table.setStyle(TableStyle([
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'), ('FONTNAME', (0, -1), (-1, -1), 'Helvetica-Bold'),
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#f1f5f9')), ('ALIGN', (1, 0), (1, -1), 'RIGHT'),
            ('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LINEBELOW', (0, 0), (-1, -1), 0.5, line)]))
        story += [Spacer(1, 6 * mm), table]

    net = Table([['Net pay', f'{CURRENCY} {money(slip.net_payable)}']], colWidths=[width / 2, width / 2])
    net.setStyle(TableStyle([('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'), ('FONTSIZE', (0, 0), (-1, -1), 13),
                             ('ALIGN', (1, 0), (1, 0), 'RIGHT'), ('BOX', (0, 0), (-1, -1), 1, ink),
                             ('TOPPADDING', (0, 0), (-1, -1), 8), ('BOTTOMPADDING', (0, 0), (-1, -1), 10)]))
    story += [Spacer(1, 8 * mm), net, Spacer(1, 4 * mm), text(f'Paid by: {slip.payment_mode or "-"}')]
    if slip.run.status != 'released':
        story.append(text('Draft for HR review. Not released to the employee.'))
    out = BytesIO()
    SimpleDocTemplate(out, pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm, topMargin=16 * mm, bottomMargin=16 * mm,
                      title=f'Payslip {slip.run.cycle_code}', author='RADAI').build(story)
    return out.getvalue()
