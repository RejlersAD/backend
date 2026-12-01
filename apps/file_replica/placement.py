"""Where does this file belong? Folder advice for a RADAI-managed project folder (no AI call, no cost).

Reads, in order of certainty:
1. an issued deliverable name '<Project No>-<Doc ID>-<Rev>_<Title>'  -> 8. Deliverables & Transmittals/<discipline>
2. a Doc ID anywhere in the name (PRO-006, INS-014...)                -> that deliverable's folder in 5. Engineering
3. keywords for the project's other folders (MoM, TQ, CRS, contract, client data, schedule...), soft-coded below
   and extendable with the setting FILE_REPLICA_PLACEMENT_RULES
4. the name's meaning against the deliverable folder titles (the same matcher as the P6 schedule import)
Only folders that exist in this project are suggested. When nothing is convincing, there is no suggestion.
"""
import re
from pathlib import PurePosixPath

from django.conf import settings

# Words that describe a file's state, not its subject: ignored when matching a name to a deliverable title.
NOISE = re.compile(r'\b(draft|final|copy|updated?|latest|new|old|issued|signed|scan(ned)?|rev\.?\s?[a-z0-9]{1,3}|v\d+(\.\d+)?|r\d+|\d{4}[-_.]?\d{2}[-_.]?\d{2}|\d{1,2}[-_.]\d{1,2}[-_.]\d{2,4})\b', re.I)
DOC_ID = re.compile(r'(?<![A-Z0-9])([A-Z]{3}-\d{3}[A-Z]?)(?![0-9])')
ISSUED = re.compile(r'^(?P<no>[^_]+?)-(?P<doc>[A-Z]{3}-\d{3}[A-Z]?)-(?P<rev>[A-Z0-9]{1,3})(?:_w\d+)?_', re.IGNORECASE)
ENGINEERING, ISSUED_ROOT = '5. Engineering', '8. Deliverables & Transmittals'

# (folder below the project root, words or extensions that point there, why). First match wins.
RULES = [
    ('3. Correspondence/Incoming', [r'\.msg$', r'\.eml$', r'\bletter\b', r'\bemail\b'], 'an e-mail or letter'),
    ('3. Correspondence/TQ-RFI', [r'\btq\b', r'\brfi\b', r'technical quer'], 'a technical query / RFI'),
    ('8. Deliverables & Transmittals/Client Comments (CRS)', [r'\bcrs\b', r'comment resolution', r'comment sheet'],
     'a client comment sheet'),
    ('8. Deliverables & Transmittals/Transmittals', [r'transmittal'], 'a transmittal'),
    ('2. Project Management/Meetings (MoM)', [r'\bmom\b', r'minutes', r'\bmeeting\b', r'\bkom\b', r'kick.?off'],
     'meeting minutes'),
    ('2. Project Management/Schedule', [r'\.xer$', r'\.mpp$', r'schedule', r'programme', r'\bp6\b'], 'a schedule'),
    ('2. Project Management/Reports', [r'progress report', r'weekly report', r'monthly report', r'status report'],
     'a progress report'),
    ('2. Project Management/Organisation & RACI', [r'\braci\b', r'organi[sz]ation chart', r'org chart'],
     'organisation / RACI'),
    ('7. Quality/Squad Checks', [r'squad check'], 'a squad check'),
    ('7. Quality/Audits & NCRs', [r'\bncr\b', r'\baudit\b', r'non.?conformance'], 'an audit or NCR'),
    ('7. Quality/Lessons Learned', [r'lessons? learn'], 'lessons learned'),
    ('1. Contract & Commercial', [r'contract', r'purchase order', r'\bpo\b', r'variation', r'invoice', r'\bloa\b',
                                  r'commercial', r'proposal', r'quotation'], 'a contract / commercial document'),
    ('6. Procurement', [r'requisition', r'vendor offer', r'\brfq\b', r'\btbe\b'], 'a procurement document'),
    ('4. Client Input Data', [r'\bclient\b', r'basis of design', r'\bbod\b', r'\bitb\b', r'scope of work', r'\bsow\b',
                              r'survey', r'as.?built', r'existing', r'company standard', r'\bdep\b', r'\bagi\b'],
     'data received from the client'),
]


def _rules():
    extra = getattr(settings, 'FILE_REPLICA_PLACEMENT_RULES', None) or []
    return [(folder, [re.compile(p, re.I) for p in patterns], why) for folder, patterns, why in list(extra) + RULES]


def folder_index(scope):
    """{folder path below the project root (lower case): real relative path} for the folders of a project."""
    from .managed import _live
    root = scope.relative_path
    index = {}
    for path in _live(scope).filter(is_directory=True).values_list('relative_path', flat=True):
        if path.startswith(root + '/'):
            index[path[len(root) + 1:].casefold()] = path
    return index


def deliverable_folders(index):
    """{Doc ID: (real path, title, discipline folder)} from '5. Engineering/5.x <Discipline>/<Doc ID> <Title>'."""
    found = {}
    for below, real in index.items():
        parts = real.split('/')[1:]
        if len(parts) == 3 and parts[0] == ENGINEERING:
            match = DOC_ID.match(parts[2])
            if match:
                found[match.group(1)] = (real, parts[2][len(match.group(1)):].strip(), parts[1])
    return found


def _issued_folder(index, discipline_folder):
    real = index.get(f'{ISSUED_ROOT}/{discipline_folder}'.casefold()) or index.get(ISSUED_ROOT.casefold())
    return real


def suggest(scope, name, index=None, deliverables=None, project_code=''):
    """{'path', 'folder', 'reason', 'confidence', 'doc_id', 'rename'} or None for one file name."""
    index = folder_index(scope) if index is None else index
    deliverables = deliverable_folders(index) if deliverables is None else deliverables
    stem = PurePosixPath(name).stem
    upper = stem.upper()
    root = scope.relative_path

    def result(real, reason, confidence, doc_id='', rename=''):
        return {'path': real, 'folder': real[len(root) + 1:] if real.startswith(root + '/') else real,
                'reason': reason, 'confidence': confidence, 'doc_id': doc_id, 'rename': rename}

    issued = ISSUED.match(name)
    if issued and issued.group('doc').upper() in deliverables:
        doc = issued.group('doc').upper()
        real = _issued_folder(index, deliverables[doc][2])
        if real:
            return result(real, f'issued file of {doc} (Rev {issued.group("rev").upper()})', 'high', doc)
    ids = [doc for doc in dict.fromkeys(DOC_ID.findall(upper)) if doc in deliverables]
    if len(ids) == 1:
        doc = ids[0]
        real, title, _discipline = deliverables[doc]
        rename = ''
        if project_code and not name.casefold().startswith(f'{project_code}-{doc}-'.casefold()):
            rename = f'{project_code}-{doc}-<Rev>_{title}{PurePosixPath(name).suffix}'
        return result(real, f'names deliverable {doc} {title}', 'high', doc, rename)
    # Meaning: the name against the deliverable folder titles (shared matcher with the P6 import).
    from apps.project_control.register_xer import similarity
    best = None
    subject = ' '.join(NOISE.sub(' ', stem.replace('_', ' ')).split())
    for doc, (real, title, discipline) in deliverables.items() if subject else ():
        score, _why = similarity({'title': title, 'discipline': ''}, {'name': subject, 'path': []})
        if score >= 0.7 and (best is None or score > best[0]):
            best = (score, doc, real, title)
    if best and best[0] >= 0.85:  # a clear deliverable title beats a topic keyword ("Cable Schedule" is not the project schedule)
        return result(best[2], f'title matches {best[1]} {best[3]}', 'medium', best[1])
    text = name.casefold()
    for folder, patterns, why in _rules():
        if any(p.search(text) for p in patterns):
            real = index.get(folder.casefold())
            if real:
                return result(real, f'looks like {why}', 'medium')
    if best:
        return result(best[2], f'title matches {best[1]} {best[3]}', 'medium' if best[0] >= 0.8 else 'low', best[1])
    return None


def suggest_many(scope, names, project_code=''):
    index = folder_index(scope)
    deliverables = deliverable_folders(index)
    return {name: suggest(scope, name, index, deliverables, project_code) for name in names}
