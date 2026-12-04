"""Split an email's text into its forward/reply chain.

Each message keeps its own headers as metadata and its body as content. Header lines are
never left in the body, so a "To:" or "Subject:" line cannot be read as a tender fact.
"""
from dataclasses import dataclass, field
from email.utils import parseaddr
import re

from .text import clean

MAX_MESSAGES = 50
_LABELS = r'(?:From|Sent|Date|To|Cc|Bcc|Subject|Sender|Reply-To|Importance|Attachments?|Message[ -]?ID)'
_HEADER_LINE = re.compile(r'^[ \t>]*(' + _LABELS + r')[ \t]*:[ \t]*(.*)$', re.I)
_SEPARATOR = re.compile(
    r'^[ \t>]*(?:-{2,}\s*(?:original\s+message|forwarded\s+message)\s*-{2,}|begin\s+forwarded\s+message\s*:)\s*$',
    re.I)
_REPLY_MARKER = re.compile(r'^[ \t>]*On\s+(.{6,80}?),\s*(.{2,120}?)\s+wrote:\s*$', re.I)
_CLOSING = re.compile(
    r'^\s*(?:(?:kind|best|warm|warmest|many)\s+regards|regards|sincerely|yours\s+(?:sincerely|faithfully)|'
    r'thanks?(?:\s+(?:and|&)\s+(?:best\s+)?regards)?|thank\s+you|best(?:\s+wishes)?|br|cheers)\s*[,.!]*\s*$', re.I)


@dataclass
class Message:
    headers: dict = field(default_factory=dict)
    body: str = ''

    def summary(self, index, location):
        sender = self.headers.get('from', '')
        name, address = parseaddr(sender)
        return {'index': index, 'location': location, 'from_name': (name or ('' if '@' in sender else sender))[:200],
                'from_address': address if '@' in address else '', 'sent': self.headers.get('sent', '')[:100],
                'subject': self.headers.get('subject', '')[:300]}


def _header_block(lines, start):
    """Return (headers, next_index) when a header block starts at `start`, else (None, start)."""
    first = _HEADER_LINE.match(lines[start])
    if not first or first.group(1).casefold() != 'from':
        return None, start
    headers, index, last = {}, start, None
    while index < len(lines):
        line = lines[index]
        match = _HEADER_LINE.match(line)
        if match:
            last = match.group(1).casefold().replace(' ', '-')
            last = {'date': 'sent', 'attachment': 'attachments'}.get(last, last)
            headers.setdefault(last, match.group(2).strip())
            index += 1
            continue
        if not line.strip():
            # Outlook separates forwarded header lines with blank lines; a blank line only
            # continues the block when another header line follows.
            following = next((i for i in range(index + 1, min(index + 3, len(lines))) if lines[i].strip()), None)
            if following is not None and _HEADER_LINE.match(lines[following]):
                index = following
                continue
            break
        if last in {'to', 'cc', 'bcc'} and (';' in line or '@' in line) and len(line) < 500:
            headers[last] = f'{headers[last]} {line.strip()}'.strip()  # wrapped recipient list
            index += 1
            continue
        break
    has_time = 'sent' in headers
    if not (has_time or ('subject' in headers and 'to' in headers)):
        return None, start
    return headers, index


def split_chain(text, top_headers=None):
    """Return the messages of an email thread, newest first."""
    lines = clean(text).split('\n')
    messages = [Message(headers=dict(top_headers or {}))]
    body = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if _SEPARATOR.match(line):
            index += 1
            continue
        headers, following = _header_block(lines, index)
        reply = None if headers else _REPLY_MARKER.match(line)
        if (headers or reply) and len(messages) < MAX_MESSAGES:
            messages[-1].body = '\n'.join(body)
            body = []
            if reply:
                headers, following = {'sent': reply.group(1).strip(), 'from': reply.group(2).strip()}, index + 1
            messages.append(Message(headers=headers))
            index = following
            continue
        body.append(line)
        index += 1
    messages[-1].body = '\n'.join(body)
    for message in messages:
        message.body = strip_signature(message.body)
    # A message with neither headers nor text is the empty wrapper of a forward. A message
    # with headers but no text is kept: who forwarded it, and when, is still evidence.
    return [message for message in messages if message.body.strip() or message.headers] or [Message()]


def strip_signature(body):
    """Drop a closing line and the short contact block that follows it."""
    lines = body.strip().split('\n')
    for index in range(len(lines) - 1, -1, -1):
        if _CLOSING.match(lines[index]):
            tail = [line for line in lines[index + 1:] if line.strip()]
            if len(tail) <= 20 and all(len(line) <= 120 for line in tail):
                return '\n'.join(lines[:index]).strip()
            break
    return body.strip()
