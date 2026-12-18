"""Company templates enclosed in place of another bid's copy (user decisions, 14 December 2026).

An RFT-driven proposal encloses each company template first in its section, in place of the
matching copy from another bid in the default supporting documents. A matching file the bid team
uploaded for this bid is used instead and the template is then left out.

- Project Organization Chart (Resources): header filled with the bid reference and revision when
  printed. Nominated persons read "To be assigned" until they can be assigned from the Employee
  master (not yet connected); a Check finding lists them and does not block publication.
- HSE Bid Technical Evaluation Questionnaire: retired 17 December 2026 (a response made for
  another bid; RADAI_PROPOSAL_RULES.md §6). Kept only so earlier versions re-render unchanged.
"""
import hashlib
import re
import shutil
from dataclasses import dataclass
from pathlib import Path

PROJECT_CHART = re.compile(r'\bproject\s+organi[sz]ation\s+chart\b', re.I)
ORG_CHART = re.compile(r'\borg(?:ani[sz]ation)?\.?\s+charts?\b', re.I)
HSE_QUESTIONNAIRE = re.compile(r'\bhse\b.*\bquestionnaire\b', re.I)
UNASSIGNED = re.compile(r'\bto\s*be\s*assign(?:ed)?\b', re.I)


@dataclass(frozen=True)
class CompanyTemplate:
    id: str
    kind: str
    config_key: str        # templates.<config_key> in the proposal configuration
    role: str              # the section's evidence role
    name: str
    origin: str
    replaces: re.Pattern   # another bid's copy (pending approval) it stands in for
    own_name: re.Pattern   # this bid's own file, by name ...
    own_folder: re.Pattern  # ... or by the folder it is filed in
    approved_signature: bool = False
    # Page 1 Contract Title cell (points, as displayed) of the template file with this SHA-256.
    title_box: tuple = ()
    title_sha256: str = ''


ORG_CHART_TEMPLATE = CompanyTemplate(
    id='template:project-organization-chart', kind='project_organization_chart', config_key='org_chart',
    role='resources', name='Project Organization Chart.docx', origin='Company Project Organization Chart template',
    replaces=PROJECT_CHART, own_name=ORG_CHART, own_folder=PROJECT_CHART)
HSE_QUESTIONNAIRE_TEMPLATE = CompanyTemplate(
    id='template:hse-questionnaire', kind='hse_questionnaire', config_key='hse_questionnaire', role='hse',
    name='HSE Bid Technical Evaluation Questionnaire.pdf',
    origin='Company HSE Bid Technical Evaluation Questionnaire template', replaces=HSE_QUESTIONNAIRE,
    own_name=HSE_QUESTIONNAIRE, own_folder=HSE_QUESTIONNAIRE, approved_signature=True,
    title_box=(458, 214.5, 770, 234.5),
    title_sha256='db1f1b3b0e2cf3ebe7a1b2bdb0140d93a976e4b2f7621badfe43d93824ddd0c3')
# The HSE questionnaire is a response made for another bid: RADAI_PROPOSAL_RULES.md §6 skips it, and
# company documents are never altered. New builds enclose it no more (the tender's questionnaire is a
# client form or an upload); it stays resolvable for versions that already pinned it.
TEMPLATES = (ORG_CHART_TEMPLATE,)
TEMPLATE_IDS = {template.id: template for template in (ORG_CHART_TEMPLATE, HSE_QUESTIONNAIRE_TEMPLATE)}


def _own_file(template, record, upload):
    """A current-bid file named, or filed in a folder named, like the template is this bid's own
    (company references and other bids' copies are not)."""
    if record.get('reuse_status') or record.get('template'):
        return False
    folder = getattr(getattr(upload, 'subfolder', None), 'name', '') or ''
    return bool(template.own_name.search(record['name']) or template.own_folder.search(folder))


def template_path(cfg, template=ORG_CHART_TEMPLATE):
    path = (cfg.get('templates') or {}).get(template.config_key)
    return Path(path) if path and Path(path).is_file() else None


def section_key(cfg, role):
    from .proposal_evidence import accepts_evidence

    return next((section['key'] for section in cfg.get('sections') or []
                 if section.get('evidence_role', section['key']) == role and accepts_evidence(section)), None)


def resources_key(cfg):
    return section_key(cfg, ORG_CHART_TEMPLATE.role)


def template_record(path, template=ORG_CHART_TEMPLATE):
    data = Path(path).read_bytes()
    record = {'id': template.id, 'name': template.name, 'sha256': hashlib.sha256(data).hexdigest(),
              'bytes': len(data), 'origin': template.origin, 'template': template.kind}
    if template.approved_signature:
        record['approved_signature'] = True
    return record


def apply_templates(cfg, evidence, manifest):
    """Put each template first in its section unless this bid has its own file of that kind;
    another bid's copy is then left out. Changes `evidence` (uploads) and `manifest` (records) in
    place; returns {template id: names left out} for the templates enclosed."""
    enclosed = {}
    if not cfg.get('rft_driven'):
        return enclosed
    for template in TEMPLATES:
        key, path = section_key(cfg, template.role), template_path(cfg, template)
        if key is None or path is None:
            continue
        records, uploads = manifest.get(key, []), evidence.get(key, [])
        if any(_own_file(template, item, upload) for item, upload in zip(records, uploads)):
            continue
        keep = [index for index, item in enumerate(records)
                if not (template.replaces.search(item['name']) and item.get('reuse_status') == 'pending_approval')]
        enclosed[template.id] = [records[index]['name'] for index in range(len(records)) if index not in keep]
        evidence[key] = [uploads[index] for index in keep]
        manifest[key] = [template_record(path, template)] + [records[index] for index in keep]
    return enclosed


def stamp_contract_title(source, target, title, template=HSE_QUESTIONNAIRE_TEMPLATE):
    """Write `title` into the Contract Title cell of page 1 (a scan), over the template's own title."""
    import pymupdf

    if hashlib.sha256(Path(source).read_bytes()).hexdigest() != template.title_sha256:
        raise ValueError(f'{template.name}: the template file changed; its Contract Title position must be reviewed.')
    with pymupdf.open(str(source)) as doc:
        page = doc[0]
        box = pymupdf.Rect(template.title_box) * page.derotation_matrix
        page.draw_rect(box, color=None, fill=(1, 1, 1), overlay=True)
        text = ' '.join(str(title).split()).upper()
        for size in (10, 9, 8, 7, 6.5, 6, 5.5, 5):
            if page.insert_textbox(box, text, fontname='hebo', fontsize=size, rotate=page.rotation) >= 0:
                break
        else:
            raise ValueError(f'{template.name}: the contract title does not fit its cell.')
        doc.save(str(target), garbage=1, deflate=True)
    return target


def with_templates(cfg, manifest, attachments, directory, facts=None):
    """Add each template's file where the manifest encloses it (the uploads hold only real files)."""
    for key, records in (manifest or {}).items():
        for index, record in enumerate(records):
            template = TEMPLATE_IDS.get(record.get('id'))
            if template is None:
                continue
            path = template_path(cfg, template)
            if path is None:
                raise FileNotFoundError(f'The {template.origin} is missing.')
            target = Path(directory) / 'templates' / key / template.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if template.title_box:
                stamp_contract_title(path, target, (facts or {})['tender_title'], template)
            else:
                shutil.copyfile(path, target)
            files = list(attachments.get(key) or [])
            files.insert(index, target)
            attachments[key] = files
    return attachments


def unassigned_positions(cfg):
    """Positions of the template's Key Nominated Persons table still reading "To be assigned"."""
    from docx import Document

    path = template_path(cfg)
    if path is None:
        return []
    positions = []
    for table in Document(str(path)).tables:
        header = [cell.text.strip().casefold() for cell in table.rows[0].cells]
        if 'position' not in header:
            continue
        at, named = header.index('position'), len(header) - 1
        for row in table.rows[1:]:
            cells = [cell.text.strip() for cell in row.cells]
            if UNASSIGNED.search(cells[named]):
                positions.append(cells[at])
    return positions
