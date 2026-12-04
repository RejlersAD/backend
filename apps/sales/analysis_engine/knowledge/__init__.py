"""Company capability profile: YAML in the repository, a questionnaire workbook for Sales.

`export_questionnaire` writes one row per discipline, certification and reference field;
`import_questionnaire` reads a filled questionnaire back and validates every value. Nothing
is assumed: a blank answer stays "unknown".
"""
from io import BytesIO
from pathlib import Path

PROFILE_PATH = Path(__file__).with_name('capability_profile.yaml')
CAPABILITY = ('unknown', 'yes', 'no', 'partner')
HELD = ('unknown', 'yes', 'no')
_SHEETS = {
    'Disciplines': ('disciplines', ('key', 'name', 'capability', 'in_house_staff', 'regions', 'notes')),
    'Certifications': ('certifications', ('key', 'name', 'held', 'expires', 'notes')),
}
_CHOICES = {'capability': CAPABILITY, 'held': HELD}


def load_profile(path=PROFILE_PATH):
    import yaml

    with open(path, encoding='utf-8') as handle:
        profile = yaml.safe_load(handle)
    # Hand-edited YAML reads an unquoted yes/no as a boolean: keep the questionnaire's words.
    for section in ('disciplines', 'certifications'):
        for row in profile.get(section, []):
            for key, value in row.items():
                if isinstance(value, bool):
                    row[key] = 'yes' if value else 'no'
    return profile


def dump_profile(profile):
    import yaml

    header = ('# Company capability profile used by the analysis engine (RADAI-DEC-0XX, Phase 4).\n'
              '# Imported from the Sales questionnaire; "unknown" means not confirmed.\n')
    return header + yaml.safe_dump(profile, sort_keys=False, allow_unicode=True, width=120)


def export_questionnaire(profile):
    """The questionnaire workbook (bytes): drop-downs for the choice columns, keys locked by convention."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    from openpyxl.worksheet.datavalidation import DataValidation

    book = Workbook()
    intro = book.active
    intro.title = 'Instructions'
    for line in (
            'Capability questionnaire for the tender analysis engine.',
            'Fill in the Disciplines, Certifications and References sheets. Do not change the key column.',
            'Capability: yes, no, partner (delivered with a partner) or unknown. Held: yes, no or unknown.',
            'Leave a cell empty if the answer is not confirmed; it is then kept as unknown.',
            f'Confirmed by (name and role): {profile.get("confirmed_by", "unknown")}',
            f'Confirmed on (date): {profile.get("confirmed_on", "unknown")}'):
        intro.append([line])
    for title, (section, columns) in _SHEETS.items():
        sheet = book.create_sheet(title)
        sheet.append(list(columns))
        for cell in sheet[1]:
            cell.font = Font(bold=True)
        for row in profile.get(section, []):
            sheet.append([row.get(column, '') for column in columns])
        for column, choices in _CHOICES.items():
            if column in columns:
                letter = chr(ord('A') + columns.index(column))
                rule = DataValidation(type='list', formula1='"' + ','.join(choices) + '"', allow_blank=True)
                sheet.add_data_validation(rule)
                rule.add(f'{letter}2:{letter}{max(2, sheet.max_row)}')
    references = book.create_sheet('References')
    fields = profile.get('references', {}).get('fields', [])
    references.append(list(fields))
    for cell in references[1]:
        cell.font = Font(bold=True)
    for row in profile.get('references', {}).get('rows', []):
        references.append([row.get(field, '') for field in fields])
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def _text(value):
    return '' if value is None else ' '.join(str(value).split())


def import_questionnaire(data, base=None):
    """(profile, errors): the base profile updated from a filled questionnaire. Nothing is written."""
    from openpyxl import load_workbook

    profile = load_profile() if base is None else base
    book = load_workbook(BytesIO(data), read_only=True, data_only=True)
    errors = []
    try:
        for title, (section, columns) in _SHEETS.items():
            if title not in book.sheetnames:
                errors.append(f'Sheet "{title}" is missing.')
                continue
            rows = list(book[title].iter_rows(values_only=True))
            header = [_text(value) for value in (rows[0] if rows else ())]
            if header[:len(columns)] != list(columns):
                errors.append(f'Sheet "{title}": the header row must be {", ".join(columns)}.')
                continue
            by_key = {row['key']: row for row in profile.get(section, [])}
            for number, row in enumerate(rows[1:], 2):
                values = dict(zip(columns, (_text(value) for value in row)))
                key = values.get('key', '')
                if not key:
                    continue
                if key not in by_key:
                    errors.append(f'Sheet "{title}" row {number}: unknown key "{key}".')
                    continue
                for column in columns[2:]:
                    value = values.get(column, '')
                    if column in _CHOICES:
                        value = value.lower() or 'unknown'
                        if value not in _CHOICES[column]:
                            errors.append(f'Sheet "{title}" row {number}: {column} must be one of '
                                          f'{", ".join(_CHOICES[column])}, not "{value}".')
                            continue
                    elif column != 'notes':
                        value = value or 'unknown'
                    by_key[key][column] = value
        if 'References' in book.sheetnames:
            fields = profile.get('references', {}).get('fields', [])
            rows = list(book['References'].iter_rows(values_only=True))
            header = [_text(value) for value in (rows[0] if rows else ())]
            if header[:len(fields)] != list(fields):
                errors.append(f'Sheet "References": the header row must be {", ".join(fields)}.')
            else:
                profile['references']['rows'] = [
                    dict(zip(fields, (_text(value) for value in row)))
                    for row in rows[1:] if any(_text(value) for value in row)]
    finally:
        book.close()
    return profile, errors
