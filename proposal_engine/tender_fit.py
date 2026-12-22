"""Checks of the written proposal against the tender itself (RADAI_PROPOSAL_RULES §8, §14).

Framework-independent. Input: each section's text as the client will read it, plus what the tender
analysis knows (its file names, the client as the tender names it, the company name). Output:
findings (severity, code, message) per section. Nothing is changed: a person fixes the text.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

# A stored upload's hash prefix ("0a1b2c3d4e5f_04_Scope of Work.pdf").
HASH_PREFIX = re.compile(r'\b[0-9a-f]{12}_[^\s/]{2,}')
ROLE_BEFORE = r'(?:Senior|Principal|Lead|Junior|Chief|Assistant|Specialist)'


def block_text(block):
    """The words of one block as printed (paragraph, bullets, table cells)."""
    parts = [str(block.get('text') or '')]
    parts += [str(item) for item in block.get('items') or []]
    parts += [str(cell) for row in block.get('rows') or [] for cell in row]
    return ' '.join(' '.join(parts).split())


def display_name(path):
    """A tender document's name as the client knows it: no folder, upload hash, order prefix or
    extension ("…/0a1b2c3d4e5f_04_1. Scope of Work.pdf" → "Scope of Work")."""
    name = PurePosixPath(str(path or '').replace('\\', '/')).name
    name = re.sub(r'^[0-9a-f]{12}_', '', name)
    name = re.sub(r'^\d{1,3}_', '', name)
    name = re.sub(r'^\d{1,2}\.\s+', '', name)
    return re.sub(r'\.(?:pdf|docx?|xlsx?|msg|pptx?|txt|zip)$', '', name, flags=re.I).strip()


def _names(paths):
    out = set()
    for path in paths or []:
        name = PurePosixPath(str(path).replace('\\', '/')).name
        if len(name) >= 8 and '.' in name:
            out.add(name.casefold())
            bare = re.sub(r'^[0-9a-f]{12}_', '', name)
            out.add(bare.casefold())
            out.add(re.sub(r'^\d{1,3}[_.\s-]+', '', bare).casefold())   # "04_Scope of Work.pdf" → "Scope of Work.pdf"
    return {name for name in out if len(name) >= 8}


def fit_issues(text, context):
    """[(severity, code, message)] for one section's printed text."""
    issues = []
    lowered = text.casefold()
    company = context.get('company') or 'Rejlers'
    names = sorted(name for name in _names(context.get('source_paths')) if name in lowered)
    if HASH_PREFIX.search(text) or names:
        shown = names[0] if names else HASH_PREFIX.search(text).group(0)
        issues.append(('ERROR', 'INTERNAL_FILE_NAME_PRINTED',
                       f'An internal file name is printed for the client ("{shown[:80]}"). Refer to the document '
                       f'by its title or number instead.'))
    swapped = re.search(rf'\b{ROLE_BEFORE}\s+{re.escape(company)}\b|\b{re.escape(company)}\s+(?:consultants?|lead|engineers?)\s+'
                        rf'(?:shall|must)\b', text)
    gendered = re.search(rf'\b{re.escape(company)}\b[^.;]{{0,120}}?\b(?:his|her)\s+(?!own\b)\w+', text)
    if swapped or gendered:
        found = (swapped or gendered).group(0)
        issues.append(('ERROR', 'TENDER_WORDING_PASTED',
                       f'Tender wording was pasted with the party name replaced ("{found[:80]}"). Rewrite it as '
                       f'{company}\'s own statement.'))
    crm, tender = context.get('crm_client') or '', context.get('tender_client') or ''
    if crm and context.get('crm_mentions') == 0 and re.search(rf'(?<!\w){re.escape(crm)}(?!\w)', text, re.I):
        named = f' It names "{tender}".' if ORGANISATION.search(tender) and crm.casefold() != tender.casefold() else ''
        issues.append(('WARN', 'CLIENT_NAME_INCONSISTENT',
                       f'The proposal names the client "{crm}", but the tender documents never do.{named} '
                       f'Check the opportunity\'s client record.'))
    return issues


# A name that reads as an organisation ("… Oil Company", "… Petrochemical Company (XYZCO) Q.P.J.S.C.").
ORGANISATION = re.compile(r'\b(?:company|corporation|group|limited|ltd|llc|plc|inc|authority|ministry|'
                          r'petroleum|petrochemical|national|holding|q\.?p\.?j\.?s\.?c|p\.?j\.?s\.?c)\b', re.I)


def section_fit(sections, context):
    """{section key: [(severity, code, message)]} for the client-facing sections."""
    out = {}
    for section in sections:
        if section.get('kind') in {'evidence', 'compliance'}:
            continue          # approved company documents and the review matrix are not re-worded
        text = ' '.join(block_text(block) for block in section.get('blocks') or []
                        if block.get('type') not in {'figure', 'upload'})
        found = fit_issues(text, context)
        if found:
            out[section['key']] = found
    return out
