"""Outlook .msg reader for tender analysis: message chain plus attachments.

Follows MS-OXMSG through olefile only. Bounded: stream sizes, attachment count, nesting depth.
RTF bodies, OLE objects and links are never decoded or followed. Content is untrusted data.
"""
import codecs
from datetime import datetime, timedelta, timezone
from email.parser import Parser
import struct

import olefile

MAGIC = bytes.fromhex('d0cf11e0a1b11ae1')
MAX_PROPERTY = 4 * 1024 * 1024       # one text property (body) stream
MAX_ATTACHMENT = 32 * 1024 * 1024    # one attachment's bytes
MAX_ATTACHMENTS = 40
MAX_DEPTH = 2                        # message -> attached message -> its attached message
_ATTACH_PREFIX = '__attach_version1.0_#'
_EMBEDDED = '__substg1.0_3701000D'
_TEXT_CODEPAGES = {874, 932, 936, 949, 950, 1250, 1251, 1252, 1253, 1254, 1255, 1256, 1257, 1258}


class MsgError(ValueError):
    pass


class _Message:
    """Properties of one message (top level or embedded) under `prefix` in the OLE archive."""

    def __init__(self, archive, prefix, top):
        self.archive, self.prefix = archive, list(prefix)
        self.properties = self._stream('__properties_version1.0', 256 * 1024) or b''
        self.header_size = 32 if top else 24
        self.codepage = self._integer(0x3FFD0003)

    def _path(self, name):
        return '/'.join(self.prefix + [name])

    def _stream(self, name, limit):
        path = self._path(name)
        if not self.archive.exists(path):
            return None
        size = self.archive.get_size(path)
        if size > limit:
            raise MsgError('property_limit')
        with self.archive.openstream(path) as stream:
            data = stream.read(size)
        if len(data) != size:
            raise MsgError('truncated')
        return data

    def _fixed(self, tag):
        for offset in range(self.header_size, len(self.properties) - 15, 16):
            if struct.unpack_from('<I', self.properties, offset)[0] == tag:
                return offset + 8
        return None

    def _integer(self, tag):
        offset = self._fixed(tag)
        return struct.unpack_from('<I', self.properties, offset)[0] if offset is not None else None

    def _time(self, tag):
        offset = self._fixed(tag)
        if offset is None:
            return ''
        ticks = struct.unpack_from('<Q', self.properties, offset)[0]
        try:
            return (datetime(1601, 1, 1, tzinfo=timezone.utc) + timedelta(microseconds=ticks // 10)
                    ).strftime('%a, %d %b %Y %H:%M:%S %z')
        except OverflowError:
            return ''

    def _encoding(self):
        page = self.codepage
        if page is None:
            return 'ascii'
        if page == 65001:
            return 'utf-8'
        if page == 1200:
            return 'utf-16-le'
        if page in _TEXT_CODEPAGES:
            return f'cp{page}'
        raise MsgError('unsupported_code_page')

    def text(self, tag, limit=MAX_PROPERTY):
        for suffix, codec in (('001F', 'utf-16-le'), ('001E', None)):
            data = self._stream(f'__substg1.0_{tag}{suffix}', limit)
            if data is not None:
                decoder = codecs.getincrementaldecoder(codec or self._encoding())(errors='replace')
                return decoder.decode(data, final=True).rstrip('\x00').replace('\x00', ' ')
        return ''

    def headers(self):
        name = self.text('0C1A', 64 * 1024)
        address = self.text('5D01', 64 * 1024) or self.text('0C1F', 64 * 1024)
        if address.upper().startswith('/O='):
            address = ''  # an Exchange directory id, not a mail address
        transport = Parser().parsestr(self.text('007D', 256 * 1024), headersonly=True)
        sent = str(transport.get('Date', '')) or self._time(0x00390040) or self._time(0x0E060040)
        sender = f'{name} <{address}>' if name and address else (name or address)
        values = {'from': sender, 'sent': sent, 'to': self.text('0E04', 64 * 1024),
                  'cc': self.text('0E03', 64 * 1024), 'subject': self.text('0037', 64 * 1024)}
        return {key: ' '.join(value.split())[:2000] for key, value in values.items() if value}

    def body(self):
        body = self.text('1000')
        if body:
            return body, ''
        html = self._stream('__substg1.0_10130102', MAX_PROPERTY)
        if html:
            from ...document_classification_msg import _PassiveText

            parser = _PassiveText()
            parser.feed(codecs.decode(html, self._encoding_html(), errors='replace'))
            parser.close()
            return ''.join(parser.parts).strip(), ''
        return '', 'msg_body_unavailable'

    def _encoding_html(self):
        page = self._integer(0x3FDE0003)
        if page in _TEXT_CODEPAGES:
            return f'cp{page}'
        return 'utf-8' if page in (None, 65001) else self._encoding()

    def attachments(self):
        names = sorted({path[len(self.prefix)] for path in self.archive.listdir(streams=True, storages=True)
                        if len(path) > len(self.prefix) and path[:len(self.prefix)] == self.prefix
                        and path[len(self.prefix)].startswith(_ATTACH_PREFIX)})
        return names[:MAX_ATTACHMENTS], len(names) > MAX_ATTACHMENTS


def _validate(data):
    if len(data) < 512 or data[:8] != MAGIC:
        raise MsgError('invalid_document')


def read_msg(data, read_attachment, depth=0):
    """Return (messages, attachments, diagnostic).

    messages: [(headers, body)] of the top message (its chain is split by the caller).
    attachments: [(name, pieces, diagnostic)] where pieces come from `read_attachment(name, data)`.
    """
    _validate(data)
    import io

    with olefile.OleFileIO(io.BytesIO(data), raise_defects=olefile.DEFECT_INCORRECT) as archive:
        if len(archive.direntries) > 20000:
            raise MsgError('structure_limit')
        return _read(archive, [], read_attachment, depth, top=True)


def _read(archive, prefix, read_attachment, depth, top):
    message = _Message(archive, prefix, top)
    body, diagnostic = message.body()
    messages = [(message.headers(), body)]
    attachments = []
    names, truncated = message.attachments()
    if truncated:
        diagnostic = diagnostic or 'attachment_limit'
    for storage in names:
        part = _Message(archive, prefix + [storage], top=False)
        part.header_size = 8
        name = (part.text('3707', 4096) or part.text('3704', 4096) or 'attachment').strip()[:200]
        if archive.exists('/'.join(prefix + [storage, _EMBEDDED])):
            if depth + 1 > MAX_DEPTH:
                attachments.append((name, [], 'attachment_depth_limit'))
                continue
            inner_messages, inner_attachments, inner_diagnostic = _read(
                archive, prefix + [storage, _EMBEDDED], read_attachment, depth + 1, top=False)
            attachments.append((name or 'Attached message', [('message', inner_messages)], inner_diagnostic))
            attachments.extend(inner_attachments)
            continue
        try:
            content = part._stream('__substg1.0_37010102', MAX_ATTACHMENT)
        except MsgError:
            attachments.append((name, [], 'attachment_too_large'))
            continue
        if content is None:
            continue  # an OLE object or a link: deliberately not read
        attachments.append((name, *read_attachment(name, content)))
    return messages, attachments, diagnostic
