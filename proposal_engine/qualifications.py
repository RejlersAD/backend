"""The Qualification Statement in the company form's layout.

RFT title and number, the centred title, the confirmation sentence, a Technical and a Commercial
Qualifications table (RFT No / RFT Title banner rows; No., Ref. No., Qualification, Justification)
and the signature block. Framework-independent: input is the opportunity facts, the company
standard and the qualification items; output is renderable blocks.
"""
from __future__ import annotations

import re

DEFAULTS = {
    'intro': ('We hereby confirm that our Bid is in full and strict compliance with all the requirements '
              'stipulated in the RFT, except for the following qualifications:'),
    'intro_none': ('We hereby confirm that our Bid is in full and strict compliance with all the requirements '
                   'stipulated in the RFT.'),
    'columns': ['No.', 'Ref. No.', 'Qualification', 'Justification'],
    'widths': [8, 24, 44, 24],
    'none': 'None',
}
KINDS = (('technical', 'Technical Qualifications'), ('commercial', 'Commercial Qualifications'))
SIGNATURE_SPACE = 48          # points left for the hand signature above "Name:"
TITLE_INDENT = 29             # points: continuation lines sit under the text after "Title: "
# Inline excerpt tags the writer sometimes copies into text, e.g. "[TR-2944A5A080A75395, ST-…]".
_TAGS = re.compile(r'\s*\[(?:\s*[A-Z]{2}-[0-9A-F]{6,}\s*,?)+\]')
MAX_ITEMS = 20


_BRACKETS = re.compile(r'\s*\[([^\[\]]{1,400})\]')


def clean_text(value, limit=600, ids=()):
    """Plain cell text without excerpt tags: hex ids, or a bracket holding only supplied ids."""
    text = _TAGS.sub('', str(value or ''))
    if ids:
        text = _BRACKETS.sub(lambda m: '' if all(token.strip() in ids for token in m.group(1).split(',')) else m.group(0),
                             text)
    return ' '.join(text.split())[:limit]


def _label_line(label, value, **extra):
    text = f'{label} {value}'
    return {'type': 'paragraph', 'text': text, 'align': 'left', **extra,
            'runs': [{'text': f'{label} ', 'bold': True}, {'text': value, 'bold': True}]}


OPEN_ROW = ['1.', '[Insert reference]', '[Insert qualification]', '[Insert justification]']


def _table(kind_title, items, rft_number, title, settings):
    rows = [[f'{number}.', item['reference'] or '-', item['qualification'], item['justification'] or '-']
            for number, item in enumerate(items, 1)]
    if not rows:   # never "None" automatically (RADAI_PROPOSAL_RULES §7): a person completes it
        rows = [list(OPEN_ROW)]
    return [
        {'type': 'paragraph', 'text': kind_title, 'align': 'left', 'runs': [{'text': kind_title, 'bold': True}]},
        {'type': 'table', 'text': '', 'columns': list(settings['columns']), 'rows': rows,
         'banner': [['RFT No:', rft_number], ['RFT Title:', title]],
         'widths': list(settings['widths']), 'header_shade': False,
         'citations': sorted({c for item in items for c in item.get('citations') or []})},
    ]


def qualification_blocks(facts, config, technical=(), commercial=()):
    """Blocks of the Qualification Statement. Items: {reference, qualification, justification, citations}."""
    settings = {**DEFAULTS, **(config.get('qualification_statement') or {})}
    company = config['company']
    rft_number = facts.get('rft_number') or 'To be confirmed'
    title = str(facts.get('tender_title') or '').upper()
    items = {'technical': list(technical)[:MAX_ITEMS], 'commercial': list(commercial)[:MAX_ITEMS]}
    # Full compliance is never stated automatically (RADAI_PROPOSAL_RULES §7): the statement keeps
    # its qualifications tables, with open fields when none were found, for a person to complete.
    blocks = [
        _label_line('RFT Title:', title),
        _label_line('RFT Number:', rft_number),
        {'type': 'paragraph', 'text': 'QUALIFICATION STATEMENT', 'align': 'center', 'space_before': 12,
         'runs': [{'text': 'QUALIFICATION STATEMENT', 'bold': True, 'size': 12}]},
        {'type': 'paragraph', 'text': settings['intro']},
    ]
    for kind, kind_title in KINDS:
        blocks += _table(kind_title, items[kind], rft_number, title, settings)
    titles = list(company.get('signatory_title') or [])
    blocks.append({'type': 'paragraph', 'text': 'Signed by:', 'align': 'left', 'space_before': 12})
    blocks.append({'type': 'paragraph', 'text': f"Name: {company['signatory']}", 'align': 'left',
                   'space_before': SIGNATURE_SPACE, 'space_after': 0})
    for index, line in enumerate(titles + [company['name']]):   # single-spaced, as in the baseline
        blocks.append({'type': 'paragraph', 'text': f'Title: {line}' if index == 0 else line, 'align': 'left',
                       'space_before': 0, 'space_after': 0,
                       **({} if index == 0 else {'indent': {'left': TITLE_INDENT, 'first': 0}})})
    return blocks


def normalise_items(raw, allowed):
    """Writer output → items citing at least one supplied excerpt. Returns (items, dropped)."""
    items, dropped = [], 0
    for entry in raw or []:
        citations = [value for value in entry.get('citations') or [] if value in allowed]
        qualification = clean_text(entry.get('qualification'), ids=allowed)
        if not citations or not qualification:
            dropped += 1
            continue
        items.append({'reference': clean_text(entry.get('reference'), 300, allowed), 'qualification': qualification,
                      'justification': clean_text(entry.get('justification'), 300, allowed), 'citations': citations})
    return items[:MAX_ITEMS], dropped
