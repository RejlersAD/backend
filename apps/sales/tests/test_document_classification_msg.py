"""Real compound-file fixtures; no Outlook application or provider calls."""
import base64
from io import BytesIO
import json
from pathlib import Path
import struct
import unittest

from apps.sales.document_classification_msg import MAX_SOURCE, MAX_TEXT, _PassiveText, extract_msg_text


FIXTURES = json.loads(Path(__file__).with_name('fixtures').joinpath('classification-messages.json').read_text('utf-8'))


class MessageExtractionTests(unittest.TestCase):
    def source(self, name='plain'):
        return base64.b64decode(FIXTURES[name])

    def test_real_unicode_message_has_headers_body_without_attachment_contents(self):
        value = self.source()
        stream = BytesIO(value)
        stream.seek(7)
        text, error = extract_msg_text(stream, len(value))
        self.assertEqual(error, '')
        for expected in ('Subject: Synthetic bid clarification', 'Sender: sender@example.invalid',
                         'Technical proposal', 'العرض الفني', '€ 123'):
            self.assertIn(expected, text)
        self.assertNotIn('Synthetic attachment content', text)
        self.assertEqual(stream.tell(), 7)
        self.assertFalse(stream.closed)

    def test_rich_message_extracts_passive_text_without_script_or_remote_urls(self):
        value = self.source('html')
        text, error = extract_msg_text(BytesIO(value), len(value))
        self.assertEqual(error, '')
        self.assertIn('Client clarification', text)
        self.assertIn('Review the attached scope', text)
        self.assertNotIn('window.officePreviewExecuted', text)
        self.assertNotIn('https://', text)
        self.assertNotIn('Synthetic attachment content', text)

    def test_html_body_labelled_us_ascii_code_page_is_read(self):
        # Outlook labels many HTML bodies with Windows code page 20127 (US-ASCII), e.g. SAP Ariba
        # invitations; the message was rejected as invalid_document before (2026-12-15).
        import olefile

        stream = BytesIO(self.source('html'))
        with olefile.OleFileIO(stream, write_mode=True) as archive:
            props = bytearray(archive.openstream('__properties_version1.0').read())
            offsets = [offset for offset in range(32, len(props), 16)
                       if struct.unpack_from('<I', props, offset)[0] in (0x3FDE0003, 0x3FFD0003)]
            self.assertTrue(offsets)
            for offset in offsets:
                struct.pack_into('<I', props, offset + 8, 20127)
            archive.write_stream('__properties_version1.0', bytes(props))
        value = stream.getvalue()
        text, error = extract_msg_text(BytesIO(value), len(value))
        self.assertEqual(error, '')
        self.assertIn('Review the attached scope', text)

    def test_missing_body_retains_headers_with_explicit_partial_diagnostic(self):
        value = self.source('empty')
        text, error = extract_msg_text(BytesIO(value), len(value))
        self.assertEqual(error, 'msg_body_unavailable')
        self.assertIn('Subject:', text)

    def test_bad_header_truncation_and_impossible_fat_are_rejected(self):
        value = self.source()
        invalid_fat = bytearray(value)
        struct.pack_into('<I', invalid_fat, 44, 0x7fffffff)
        for payload in (b'not a message', value[:200], value[:-1], bytes(invalid_fat)):
            with self.subTest(size=len(payload)):
                self.assertEqual(extract_msg_text(BytesIO(payload), len(payload)), ('', 'invalid_document'))

    def test_oversized_message_returns_before_read(self):
        class Unreadable:
            def tell(self):
                return 0

            def seek(self, position):
                self.position = position

            def read(self, *args):
                raise AssertionError('Oversized message must not be parsed')

        self.assertEqual(extract_msg_text(Unreadable(), MAX_SOURCE + 1), ('', 'source_too_large'))

    def test_html_omits_nested_active_content_and_bounds_text(self):
        parser = _PassiveText()
        parser.feed('<h1>Visible</h1><svg><text>Hidden</text></svg><script>secret()</script><p>' + 'x' * (MAX_TEXT * 2) + '</p>')
        result = ''.join(parser.parts)
        self.assertIn('Visible', result)
        self.assertNotIn('Hidden', result)
        self.assertNotIn('secret', result)
        self.assertLessEqual(len(result), MAX_TEXT)


if __name__ == '__main__':
    unittest.main()
