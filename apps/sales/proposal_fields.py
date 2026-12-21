"""Open "[Insert …]" fields of a submission-order technical proposal: list, suggest and fill.

Each field is an occurrence of an "[Insert …]" text (or a configured client-form phrase) in a
section's stored item text, identified by section, block path and occurrence. A reviewer fills it
from:
- a person in the Employee Master Data (name, position and work email only; telephone, fax and
  address come from the company office, and a mobile number is entered by hand), chosen once for
  all fields of that person's group (the same table column, or the same paragraph);
- company data (office, address, telephone, fax, email; ISO certificates from the Company Evidence
  Library), offered as suggestions;
- manual entry.
The signature, stamp and signing-date fields are filled by the build itself (stored signature;
"Finalize"), never here.

Filling rewrites the stored item text of the affected sections and re-renders the proposal in one
reviewer edit (no AI, no tender access). Access follows the proposal's update permission; people
are offered only as far as the existing Employee Master Data directory shows them to the user.
"""
from __future__ import annotations

import copy
import re

from rest_framework.exceptions import PermissionDenied, ValidationError

MAX_VALUE = 500
PERSON = {
    'name': re.compile(r'^\[insert (full )?name\]$', re.I),
    'position': re.compile(r'\b(position|designation|job title|title)\b', re.I),
    'email': re.compile(r'\be-?mail\b', re.I),
    'telephone': re.compile(r'\b(telephone|tel|phone number)\b', re.I),
    'fax': re.compile(r'\bfax\b', re.I),
    'mobile': re.compile(r'\bmobile\b', re.I),
    'address': re.compile(r'\baddress\b', re.I),
}
NAME_AND_PHONE = re.compile(r'^\[insert (host )?name and phone\]$', re.I)
QATAR_OR_REGISTERED = re.compile(r'\b(qatar|registered office)\b', re.I)
ISO = re.compile(r'\b(iso|certificate)\b', re.I)
SOFTWARE = re.compile(r'\b(version|make|model|plotter|licen[cs]e|software)\b', re.I)


def _settings(cfg):
    from proposal_engine.submission_document import field_settings

    return field_settings(cfg)


def _rich(block):
    return isinstance(block.get('rich'), dict)


def _plain_cells(block):
    """(row, column, text) of a drafted (plain) table or list: header row -1, items as rows."""
    if block.get('type') == 'table':
        for c, value in enumerate(block.get('columns') or []):
            yield -1, c, value
        for r, row in enumerate(block.get('rows') or []):
            for c, value in enumerate(row):
                yield r, c, value
    else:
        for r, value in enumerate(block.get('items') or []):
            yield r, 0, value


def _walk(blocks, path=()):
    """(path, block, cell) of every text-bearing block. Rich tables nest blocks in cells (path
    continues inside the cell); a drafted (plain) table or list ends its path at the cell."""
    for index, block in enumerate(blocks):
        if block.get('type') == 'table' and _rich(block):
            for r, row in enumerate(block['rich']['rows']):
                first = ' '.join((row['cells'][0]['blocks'][0].get('text') or '').split()) \
                    if row['cells'] and row['cells'][0]['blocks'] else ''
                for c, cell in enumerate(row['cells']):
                    for item in _walk(cell['blocks'], path + (index, r, c)):
                        yield item[0], item[1], {'table': path + (index,), 'row': r, 'column': c, 'row_label': first}
        elif not _rich(block) and (block.get('type') == 'table' or block.get('items')):
            rows = block.get('rows') or []
            for r, c, value in _plain_cells(block):
                first = ' '.join(str(rows[r][0] if r >= 0 and rows[r] else '').split()) \
                    if block.get('type') == 'table' else ''
                yield (path + (index, r, c), {'text': value if isinstance(value, str) else ''},
                       {'table': path + (index,), 'row': r, 'column': c, 'row_label': first})
        else:
            yield path + (index,), block, None


def _block_at(blocks, path):
    """The block a field path names, or (plain table or list, row, column) for a drafted cell."""
    block, rest = None, list(path)
    current = blocks
    while rest:
        index = rest.pop(0)
        block = current[index]
        if rest:
            r, c = rest.pop(0), rest.pop(0)
            if not _rich(block):
                return block, r, c
            current = block['rich']['rows'][r]['cells'][c]['blocks']
    return block


def _attribute(label, row_label):
    if NAME_AND_PHONE.match(label):
        return 'name_and_phone'
    for name, pattern in PERSON.items():
        if pattern.search(label) and not (name == 'address' and QATAR_OR_REGISTERED.search(label)):
            return name
    for name, pattern in PERSON.items():
        if name != 'name' and row_label and pattern.search(row_label) and label.casefold() == '[insert]':
            return name
    return None


def _kind(label, attribute, settings):
    if label == settings['signature']:
        return 'signature'
    if label in (settings['stamp'], settings['issue_date']):
        return 'finalize'
    if attribute in ('name', 'name_and_phone') or (attribute == 'position'):
        return 'person'
    if attribute in ('telephone', 'fax', 'address', 'email') and not QATAR_OR_REGISTERED.search(label):
        return 'person' if attribute == 'email' else 'company'
    if ISO.search(label):
        return 'iso'
    if SOFTWARE.search(label):
        return 'software'
    return 'manual'


def catalogue(content):
    """Every open field of the version: id, section, label, kind, attribute, group, context."""
    from .proposal_engine_service import version_config

    cfg = version_config(content)
    settings = _settings(cfg)
    pattern = settings['pattern']
    fields = []
    for section in content.get('sections') or []:
        for path, block, cell in _walk(section.get('blocks') or []):
            text = block.get('text') or ''
            for occurrence, match in enumerate(pattern.finditer(text)):
                label = match.group(0)
                attribute = _attribute(label, (cell or {}).get('row_label', ''))
                group = (f"{section['key']}|t{'.'.join(map(str, cell['table']))}|c{cell['column']}" if cell
                         else f"{section['key']}|p{'.'.join(map(str, path))}")
                fields.append({
                    'id': f"{section['key']}|{'.'.join(map(str, path))}|{occurrence}",
                    'section_key': section['key'], 'number': str(section.get('number') or ''),
                    'section': section.get('title') or section['key'], 'label': label,
                    'kind': _kind(label, attribute, settings), 'attribute': attribute, 'group': group,
                    'row': cell['row'] if cell else None,
                    'context': ((cell or {}).get('row_label') or text)[:160],
                })
    # A table column holding the same person attribute twice is a list of people: one group per row.
    seen = {}
    for field in fields:
        if field['kind'] == 'person':
            seen.setdefault((field['group'], field['attribute']), []).append(field)
    for (group, _), items in seen.items():
        if len(items) > 1:
            for field in fields:
                if field['group'] == group and field['row'] is not None:
                    field['group'] = f"{group}|r{field['row']}"
    return fields


def company_suggestions(cfg):
    office = (cfg['company'].get('office') or {})
    values = {'company': cfg['company'].get('name'), 'address': office.get('address'),
              'telephone': office.get('telephone'), 'fax': office.get('fax'), 'email': office.get('email')}
    return {key: value for key, value in values.items() if value}


def _iso_suggestions():
    from .company_evidence_models import CompanyEvidenceDocument

    rows = CompanyEvidenceDocument.objects.filter(status='approved', title__iregex=r'\miso\M').order_by('title')[:20]
    return [{'label': row.title, 'value': f"{row.title}" + (f", valid until {row.valid_until:%d %B %Y}"
                                                             if row.valid_until else ''),
             'source': 'Company Evidence Library'} for row in rows]


def _suggestions(field, company, iso):
    labels = {'address': 'Office address', 'telephone': 'Office telephone', 'fax': 'Office fax',
              'email': 'Office email', 'company': 'Company name'}
    if re.search(r'address and contact', field['label'], re.I) and company.get('address'):
        return [{'label': 'Office address and telephone',
                 'value': f"{company['address']}; Tel. {company.get('telephone', '')}".strip('; '),
                 'source': 'Company data'}]
    if field['kind'] == 'company':
        key = field['attribute']
        return [{'label': labels[key], 'value': company[key], 'source': 'Company data'}] if key in company else []
    if field['kind'] == 'person' and field['attribute'] == 'email' and 'email' in company:
        return [{'label': labels['email'], 'value': company['email'], 'source': 'Company data'}]
    if field['kind'] == 'iso':
        return iso
    return []


def list_fields(actor, quote_id):
    from .proposal_engine_service import version_config
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id)
    latest = quote.technical_proposal_versions.order_by('-version').first()
    if latest is None or not version_config(latest.content).get('submission_form'):
        return {'version': latest.version if latest else None, 'fields': [], 'issue': None}
    cfg = version_config(latest.content)
    company, iso = company_suggestions(cfg), _iso_suggestions()
    fields = catalogue(latest.content)
    for field in fields:
        field['suggestions'] = _suggestions(field, company, iso)
        field['fillable'] = field['kind'] not in ('signature', 'finalize')
    meta = latest.content.get('build_meta') or {}
    return {'version': latest.version, 'fields': fields, 'issue': meta.get('issue') or {'stage': 'draft'},
            'missing': [{'title': m.get('title'), 'items': m.get('items')} for m in meta.get('missing_sections') or []],
            'open_forms': meta.get('open_forms') or []}


# --- people (Employee Master Data) ---------------------------------------------------------

def _directory(actor):
    """The Employee Master Data rows this user may see, by the directory's own rule (HR sees all;
    others see themselves and their direct reports)."""
    from django.db.models import Q

    from apps.hr_core.models import EmployeeMaster
    from apps.hr_core.views import _is_hr

    rows = EmployeeMaster.objects.exclude(employment_status='exited').filter(is_test_person=False,
                                                                           protected_identity=False)
    return rows if _is_hr(actor) else rows.filter(Q(user=actor) | Q(manager__user=actor))


def _work_email(employee, cfg):
    domain = str(cfg['company'].get('contact_email') or '').rpartition('@')[2].casefold()
    email = str(employee.email or '').strip()
    return email if domain and email.casefold().endswith('@' + domain) else ''


def _person(employee, cfg):
    return {'id': str(employee.pk), 'name': employee.get_full_name(),
            'position': employee.designation or employee.job_title_uae or '',
            'email': _work_email(employee, cfg)}


def search_people(actor, quote_id, query):
    from .proposal_engine_service import version_config
    from .proposal_workspace_service import _quote

    quote = _quote(actor, quote_id, write=True)
    query = ' '.join(str(query or '').split())[:80]
    if len(query) < 2:
        raise ValidationError({'q': 'Type at least 2 letters of the name.'})
    latest = quote.technical_proposal_versions.order_by('-version').first()
    cfg = version_config(latest.content) if latest else None
    rows = _directory(actor)
    for part in query.split()[:3]:
        from django.db.models import Q

        rows = rows.filter(Q(first_name__icontains=part) | Q(last_name__icontains=part)
                           | Q(preferred_given_name__icontains=part))
    return {'people': [_person(row, cfg) for row in rows.order_by('first_name', 'last_name')[:20]]}


# --- filling --------------------------------------------------------------------------------

def _replace_text(text, pattern, occurrence, value):
    matches = list(pattern.finditer(text or ''))
    if occurrence >= len(matches):
        raise ValidationError({'fields': 'A field changed since the list was loaded. Refresh and try again.'})
    start, end = matches[occurrence].span()
    return text[:start] + value + text[end:]


def _replace_plain(target, pattern, occurrence, value):
    """A drafted (plain) block or cell with its n-th field replaced, in place."""
    if isinstance(target, tuple):
        block, r, c = target
        if block.get('type') == 'table':
            row = block['columns'] if r < 0 else block['rows'][r]
            row[c] = _replace_text(row[c], pattern, occurrence, value)
        else:
            block['items'][r] = _replace_text(block['items'][r], pattern, occurrence, value)
        return
    runs = target.get('runs') or []
    if runs and ''.join(str(run.get('text') or '') for run in runs) == (target.get('text') or ''):
        # drafted runs show the text: they change with it, keeping their look
        target['runs'] = _replace_runs(runs, 'text', pattern, occurrence, value)
        target['text'] = ''.join(run['text'] for run in target['runs'])
    else:
        target['text'] = _replace_text(target.get('text') or '', pattern, occurrence, value)


def _replace_runs(runs, key, pattern, occurrence, value):
    """Runs with their n-th field replaced by `value`: the first run the field touches takes the
    value (and its look); later ones keep only their text after the field."""
    text = ''.join(run[key] for run in runs)
    matches = list(pattern.finditer(text))
    if occurrence >= len(matches):
        raise ValidationError({'fields': 'A field changed since the list was loaded. Refresh and try again.'})
    start, end = matches[occurrence].span()
    out, position, inserted = [], 0, False
    for run in runs:
        run_start, run_end = position, position + len(run[key])
        position = run_end
        if run_end <= start or run_start >= end:
            out.append(dict(run))
            continue
        before = run[key][:max(0, start - run_start)]
        after = run[key][end - run_start:] if run_end > end else ''
        piece = before + ('' if inserted else value) + after
        inserted = True
        if piece:
            out.append({**run, key: piece})
    return out


def _replace_occurrence(block, pattern, occurrence, value):
    """The block with its n-th field replaced by `value` (runs keep their formatting)."""
    out = _replace_runs(block['rich'].get('runs') or [], 't', pattern, occurrence, value)
    result = copy.deepcopy(block)
    result['rich']['runs'] = out
    result['text'] = ''.join(run['t'] for run in out)
    return result


def _reproject(block):
    """A table's text projection (columns, rows) follows its filled cells; validation re-applies
    the projection to the cells, so a stale one would put the field back."""
    from proposal_engine.rich_blocks import _project_table

    if block.get('type') == 'table' and isinstance(block.get('rich'), dict):
        for row in block['rich'].get('rows') or []:
            for cell in row.get('cells') or []:
                for inner in cell.get('blocks') or []:
                    _reproject(inner)
        _project_table(block)
    return block


def _check_value(value, multiline=False):
    if not isinstance(value, str):
        raise ValidationError({'value': 'A value is text.'})
    value = value.strip() if multiline else ' '.join(value.split())
    if not value or len(value) > MAX_VALUE:
        raise ValidationError({'value': f'A value has 1 to {MAX_VALUE} characters.'})
    if re.search(r'\[insert', value, re.I):
        raise ValidationError({'value': 'A value cannot contain another "[Insert …]" field.'})
    return value


def person_values(actor, cfg, fields, group, employee_id):
    """{field id: value} for one person's group: name, position and work email from the Employee
    Master Data; telephone, fax and address from the company office. A mobile number stays open."""
    import uuid

    try:
        employee = _directory(actor).get(pk=uuid.UUID(str(employee_id)))
    except Exception:
        raise PermissionDenied('This person is not available to you in the Employee Master Data.') from None
    person = _person(employee, cfg)
    company = company_suggestions(cfg)
    values = {}
    for field in fields:
        if field['group'] != group or not field.get('attribute'):
            continue
        attribute = field['attribute']
        value = {'name': person['name'], 'position': person['position'], 'email': person['email'],
                 'telephone': company.get('telephone'), 'fax': company.get('fax'),
                 'address': company.get('address') if field['kind'] != 'manual' else None,
                 'name_and_phone': f"{person['name']}, Tel. {company['telephone']}" if company.get('telephone')
                 else None}.get(attribute)
        if value:
            values[field['id']] = value
    if not values:
        raise ValidationError({'person': 'None of this group\'s fields can be filled from the Employee Master Data.'})
    return values, person


def request_fill(actor, quote_id, payload):
    """Fill fields and re-render in one reviewer edit. Payload: expected_version, reason and
    `values` [{id, value}] and/or `person` {employee_id, group}."""
    from .proposal_engine_service import _queue_edit, version_config

    if not isinstance(payload, dict) or not {'expected_version', 'reason'} <= set(payload) \
            or set(payload) - {'expected_version', 'reason', 'values', 'person'} \
            or not (payload.get('values') or payload.get('person')):
        raise ValidationError({'detail': 'Provide expected_version, reason and values or a person.'})
    values = payload.get('values') or []
    if not isinstance(values, list) or len(values) > 200:
        raise ValidationError({'values': 'Provide at most 200 field values.'})

    def prepare(latest):
        cfg = version_config(latest.content)
        if not cfg.get('submission_form'):
            raise ValidationError({'detail': 'Fields are filled here for submission-order proposals.'})
        fields = {field['id']: field for field in catalogue(latest.content)}
        chosen = {}
        person = None
        if payload.get('person'):
            item = payload['person']
            if not isinstance(item, dict) or set(item) != {'employee_id', 'group'}:
                raise ValidationError({'person': 'Provide employee_id and group.'})
            filled, person = person_values(actor, cfg, list(fields.values()), item['group'], item['employee_id'])
            chosen.update(filled)
        for item in values:
            if not isinstance(item, dict) or set(item) != {'id', 'value'} or item['id'] not in fields:
                raise ValidationError({'values': 'A field changed since the list was loaded. Refresh and try again.'})
            field = fields[item['id']]
            if field['kind'] in ('signature', 'finalize'):
                raise ValidationError({'values': f"{field['label']} is filled by the build (signature or Finalize)."})
            chosen[item['id']] = _check_value(item['value'], multiline=field['attribute'] == 'address')
        pattern = _settings(cfg)['pattern']
        sections = {s['key']: copy.deepcopy(s.get('blocks') or []) for s in latest.content.get('sections') or []}
        # Highest occurrence first, so earlier occurrences in the same block keep their number.
        order = sorted(chosen, key=lambda fid: (fid.rsplit('|', 1)[0], -int(fid.rsplit('|', 1)[1])))
        touched = {}
        for fid in order:
            key, path, occurrence = fid.split('|')
            indices = tuple(int(i) for i in path.split('.'))
            blocks = sections[key]
            target = _block_at(blocks, indices)
            if isinstance(target, tuple) or not _rich(target):   # drafted (tailored) text
                _replace_plain(target, pattern, int(occurrence), chosen[fid])
            else:
                replaced = _replace_occurrence(target, pattern, int(occurrence), chosen[fid])
                target.clear()
                target.update(replaced)
            touched[key] = blocks
        from proposal_engine.rich_blocks import RichBlockError, validate_block

        for blocks in touched.values():
            for block in blocks:
                _reproject(block)
        try:
            checked = {key: [validate_block(b) if _rich(b) else b for b in blocks] for key, blocks in touched.items()}
        except RichBlockError as error:
            raise ValidationError({'values': str(error)}) from None
        record = [{'id': fid, 'label': fields[fid]['label'], 'section': fields[fid]['section_key']} for fid in chosen]
        return {'field_values': {'sections': checked, 'filled': record,
                                 **({'person': {'id': person['id'], 'name': person['name']}} if person else {})}}

    return _queue_edit(actor, quote_id, payload, prepare, 'technical_proposal_fields_filled')
