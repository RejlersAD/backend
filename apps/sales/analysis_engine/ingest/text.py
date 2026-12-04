"""Tender-neutral text clean-up shared by every reader.

Only generic mail-client, portal and document-production boilerplate is removed here;
nothing is specific to one client, tender or portal.
"""
import re

# Rewritten links added by mail security gateways (the original URL is not tender content).
_SAFE_LINK = re.compile(r'<?https?://[\w.-]*safelinks\.protection\.outlook\.com/\S*>?', re.I)
_URL_ONLY = re.compile(r'^\s*<?(?:https?://|www\.)\S+>?\s*$', re.I)
# A line that only repeats mail-security or notification boilerplate.
_NOTICE_LINES = re.compile(
    r'^\s*(?:'
    r'you\s+don.t\s+often\s+get\s+e-?mail\s+from\b.*|'
    r'.*\blearn\s+why\s+this\s+is\s+important\.?|'
    r'(?:\[?(?:caution|external|warning)\]?\s*[:\-]\s*)?this\s+(?:e-?mail|message)\s+(?:originated|was\s+sent)\s+from\s+outside\b.*|'
    r'\[?(?:external\s+(?:e-?mail|sender)|caution\s*:\s*external)\]?.*|'
    r'please\s+do\s+not\s+reply\s+to\s+this\s+(?:e-?mail|message)\b.*|'
    r'this\s+is\s+an\s+(?:automated|automatically\s+generated)\s+(?:e-?mail|message|notification)\b.*|'
    r'(?:to\s+)?unsubscribe\b.*'
    r')$', re.I)
# A paragraph that starts like a legal disclaimer or a notification footer is dropped whole.
_FOOTER_START = re.compile(
    r'^\s*(?:disclaimer\b|confidentiality\s+notice\b|'
    r'this\s+(?:e-?mail|message|communication)(?:\s+and\s+any\s+(?:files|attachments)[^.]*?)?\s+'
    r'(?:is|are|may\s+be)\s+(?:confidential|intended|privileged)\b|'
    r'you\s+(?:are\s+)?receiv(?:ed|ing)\s+this\s+(?:e-?mail|message|notification)\s+because\b|'
    r'if\s+you\s+(?:are\s+not|have\s+received\s+this)\s+(?:the\s+intended\s+recipient|(?:e-?mail|message)\s+in\s+error)\b)',
    re.I)
_HYPHEN_BREAK = re.compile(r'(\b[^\W\d_]{2,})-\n([a-z]{2,})')
_SPACES = re.compile(r'[ \t ]+')


def normalise(text):
    """Line endings, NUL characters and repeated spaces."""
    text = str(text or '').replace('\x00', '').replace('\r\n', '\n').replace('\r', '\n')
    return '\n'.join(_SPACES.sub(' ', line).rstrip() for line in text.split('\n'))


def repair_hyphenation(text):
    """Join words a PDF line break split with a hyphen ("assur-\\nance" -> "assurance")."""
    return _HYPHEN_BREAK.sub(r'\1\2', text)


def strip_boilerplate(text):
    """Remove mail-security notices, rewritten links, URL-only lines and footer paragraphs."""
    text = _SAFE_LINK.sub('', text)
    kept, skipping = [], False
    for line in text.split('\n'):
        if not line.strip():
            skipping = False
            kept.append('')
            continue
        if skipping:
            continue
        if _FOOTER_START.match(line):
            skipping = True
            continue
        if _NOTICE_LINES.match(line) or _URL_ONLY.match(line):
            continue
        kept.append(line)
    return collapse_blank_lines('\n'.join(kept))


def collapse_blank_lines(text):
    return re.sub(r'\n{3,}', '\n\n', text).strip()


def clean(text):
    return strip_boilerplate(normalise(text))


def split_chunks(location, text, size):
    """Split text into chunks of at most `size` characters, preferring line boundaries."""
    chunks, part, start = [], 1, 0
    text = text.strip()
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind('\n', start + size // 2, end)
            end = cut + 1 if cut > start else end
        value = text[start:end].strip()
        if value:
            chunks.append((f'{location}, part {part}'[:120], value))
            part += 1
        start = end
    return chunks
