"""Phase 3: dates, times and deadline fields, each with the rule that found it.

Dates: 29.11.2026, 29/11/2026, 29-11-2026, 2026-11-29, "29 November 2026", "29th Nov 2026",
"Nov 29, 2026", "November 29 2026". Times: "10 PM", "10:30 pm", "22:00", "2200 hrs", "10.00 am".
Time zones: GST, Gulf Standard Time, UAE time, UTC+4 / +04:00 (all Asia/Dubai).
Numeric dates are read day first; a date that could be read either way is flagged
`day_first_assumed`, so a person can confirm it. No tender-specific wording is used.
"""
from datetime import date
import re

_MONTHS = {name: number for number, names in enumerate((
    ('jan', 'january'), ('feb', 'february'), ('mar', 'march'), ('apr', 'april'), ('may',), ('jun', 'june'),
    ('jul', 'july'), ('aug', 'august'), ('sep', 'sept', 'september'), ('oct', 'october'),
    ('nov', 'november'), ('dec', 'december')), 1) for name in names}
_MONTH = r'(?P<month_name>' + '|'.join(sorted(_MONTHS, key=len, reverse=True)) + r')\.?'
_DAY = r'(?P<day>[0-3]?\d)(?:st|nd|rd|th)?'
_YEAR = r'(?P<year>20\d\d)'

DATE_RULES = (
    ('date.iso', re.compile(r'\b(?P<year>20\d\d)-(?P<month>[01]?\d)-(?P<day>[0-3]?\d)\b')),
    ('date.numeric', re.compile(r'\b(?P<a>[0-3]?\d)(?P<sep>[./-])(?P<b>[0-3]?\d)(?P=sep)(?P<year>20\d\d)\b')),
    ('date.day_month_name', re.compile(rf'\b{_DAY}(?:\s+of)?[\s-]+{_MONTH}[\s,-]+{_YEAR}\b', re.I)),
    ('date.month_name_day', re.compile(rf'\b{_MONTH}\s+{_DAY},?\s+{_YEAR}\b', re.I)),
)
# A time just after the date (matched at the date's end; no ^ anchor, which pattern.match(text, pos) ignores): "at 10 PM", ", 22:00", "2200 hrs", "10.00 am".
_TIME = re.compile(
    r'[\s,]*(?:at|by|before|until|till|on|@|-)?\s*(?:'
    r'(?P<h12>1[0-2]|0?[1-9])(?:[:.](?P<m12>[0-5]\d))?\s*(?P<ampm>[ap])\.?\s*m\b\.?|'
    r'(?P<h24>[01]?\d|2[0-3])[:.](?P<m24>[0-5]\d)(?:\s*(?:hrs?|hours|h)\b)?|'
    r'(?P<hm>(?:[01]\d|2[0-3])[0-5]\d)\s*(?:hrs?|hours|h)\b)', re.I)
# A time shortly before the date: "10 PM on 29.11.2026".
_TIME_BEFORE = re.compile(
    r'(?:(?P<h12>1[0-2]|0?[1-9])(?:[:.](?P<m12>[0-5]\d))?\s*(?P<ampm>[ap])\.?\s*m\b\.?|'
    r'(?P<h24>[01]?\d|2[0-3])[:.](?P<m24>[0-5]\d)(?:\s*(?:hrs?|hours|h)\b)?)\s*(?:on|,)?\s*$', re.I)
_ZONE = re.compile(
    r'[\s,(]*(?:gst|gulf\s+standard\s+time|uae\s+(?:local\s+)?time|(?:utc|gmt)\s*\+\s*0?4(?::?00)?|\+04:?00)\b\)?', re.I)
ZONE_NAME = 'Asia/Dubai'


def _time(match):
    if match is None:
        return ''
    if match.group('ampm'):
        hour = int(match.group('h12')) % 12 + (12 if match.group('ampm').lower() == 'p' else 0)
        return f'{hour:02d}:{int(match.group("m12") or 0):02d}'
    if 'hm' in match.groupdict() and match.group('hm'):
        return f'{match.group("hm")[:2]}:{match.group("hm")[2:]}'
    return f'{int(match.group("h24")):02d}:{match.group("m24")}'


def _date(rule_id, match):
    """(date, day_first_assumed) or (None, False) for an impossible date."""
    groups = match.groupdict()
    year = int(groups['year'])
    assumed = False
    if rule_id == 'date.numeric':
        first, second = int(groups['a']), int(groups['b'])
        day, month = first, second
        if second > 12 and first <= 12:  # only month-first is possible
            day, month = second, first
        elif first <= 12 and second <= 12 and first != second:
            assumed = True
    elif groups.get('month_name'):
        day, month = int(groups['day']), _MONTHS[groups['month_name'].lower().rstrip('.')]
    else:
        day, month = int(groups['day']), int(groups['month'])
    try:
        return date(year, month, day), assumed
    except ValueError:
        return None, False


def find_datetimes(text):
    """[{date, time, zone, rule_id, day_first_assumed, start, end, raw}] in reading order."""
    text = str(text or '')
    found, taken = [], []
    for rule_id, pattern in DATE_RULES:
        for match in pattern.finditer(text):
            if any(start < match.end() and match.start() < end for start, end in taken):
                continue
            value, assumed = _date(rule_id, match)
            if value is None:
                continue
            end = match.end()
            after = _TIME.match(text, end)
            time_rule = 'time.after_date' if after else ''
            if after:
                end = after.end()
            else:
                before = _TIME_BEFORE.search(text[max(0, match.start() - 20):match.start()])
                after = before
                time_rule = 'time.before_date' if before else ''
            zone = _ZONE.match(text, end)
            if zone:
                end = zone.end()
            taken.append((match.start(), end))
            found.append({'date': value.isoformat(), 'time': _time(after), 'zone': ZONE_NAME if zone else '',
                          'rule_id': rule_id, 'time_rule': time_rule, 'day_first_assumed': assumed,
                          'start': match.start(), 'end': end, 'raw': text[match.start():end].strip()})
    return sorted(found, key=lambda item: item['start'])


# Which milestone a date belongs to, from the words just before it (same sentence).
DEADLINE_RULES = (
    ('clarification_deadline', 'deadline.clarification',
     r'\b(?:clarifications?|quer(?:y|ies)|questions?|rfis?|technical\s+queries)\b'),
    ('site_visit', 'deadline.site_visit', r'\b(?:site\s+visit|pre-?bid\s+meeting|pre-?tender\s+meeting|kick-?off)\b'),
    ('submission_deadline', 'deadline.submission',
     r'\b(?:submission|submit(?:ted)?|due(?:\s+date)?|closing(?:\s+date)?|closes?|deadline|bid\s+due|'
     r'tender\s+(?:closing|due)|on\s+or\s+before|no\s+later\s+than|response\s+due)\b'),
    ('award_date', 'deadline.award', r'\b(?:award|contract\s+signature)\b'),
    ('start_date', 'deadline.start', r'\b(?:commencement|start\s+date|mobili[sz]ation)\b'),
)
_COMPILED = tuple((field, rule_id, re.compile(pattern, re.I)) for field, rule_id, pattern in DEADLINE_RULES)
_SENTENCE_START = re.compile(r'[.;:!?\n]\s*(?=[^.;:!?\n]*$)')


def deadline_fields(text):
    """[{field, rule_id, date, time, zone, ..., context}] for dates whose sentence names a milestone."""
    text = str(text or '')
    results = []
    for found in find_datetimes(text):
        window = text[max(0, found['start'] - 160):found['start']]
        boundary = _SENTENCE_START.search(window)
        context = window[boundary.end():] if boundary else window
        # The milestone word nearest the date wins ("after the site visit, offers are due on ...").
        best = None
        for field, rule_id, pattern in _COMPILED:
            hits = list(pattern.finditer(context))
            if hits and (best is None or hits[-1].end() > best[2].end()):
                best = (field, rule_id, hits[-1])
        if best:
            sentence_end = re.search(r'[.;!?\n]', text[found['end']:])
            tail = text[found['end']:found['end'] + (sentence_end.start() if sentence_end else 80)]
            results.append({**found, 'field': best[0], 'field_rule': best[1], 'matched': best[2].group(0),
                            'context': (context + text[found['start']:found['end']] + tail).strip()})
    return results
