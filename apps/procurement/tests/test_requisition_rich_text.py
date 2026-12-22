"""Formatted PR text stays readable wherever formatting cannot be shown."""

from django.test import SimpleTestCase

from apps.procurement.services.requisition_rich_text import is_rich_text, plain_text


class RequisitionRichTextTests(SimpleTestCase):
    def test_engineering_notation_is_not_mistaken_for_formatting(self):
        for value in ('Valve <DN50>', 'a < b and c > d', 'x <b and y> z', '', None):
            self.assertFalse(is_rich_text(value), value)
            self.assertEqual(plain_text(value), value or '')
        for value in ('<b>Bold</b>', 'one<br>two', '<td style="color: red">x</td>'):
            self.assertTrue(is_rich_text(value), value)

    def test_table_becomes_readable_lines(self):
        value = '<p>Scope</p><table><tr><th>Item</th><th>Price</th></tr><tr><td>SIL &amp; PHA</td><td>100</td></tr></table>'
        self.assertEqual(plain_text(value).splitlines(), ['Scope', 'Item | Price', 'SIL & PHA | 100'])
