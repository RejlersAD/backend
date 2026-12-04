"""Analysis engine v2, Phase 4: capability profile, questionnaire export and import."""
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import SimpleTestCase
from openpyxl import load_workbook

from apps.sales.analysis_engine.knowledge import (CAPABILITY, dump_profile, export_questionnaire,
                                                  import_questionnaire, load_profile)


def fill(data, edits):
    """Apply {(sheet, row, column): value} to a questionnaire and return its bytes."""
    book = load_workbook(BytesIO(data))
    for (sheet, row, column), value in edits.items():
        book[sheet].cell(row=row, column=column, value=value)
    buffer = BytesIO()
    book.save(buffer)
    return buffer.getvalue()


class CapabilityProfileTests(SimpleTestCase):
    def test_committed_profile_assumes_nothing(self):
        profile = load_profile()
        values = [row[field] for row in profile['disciplines'] for field in ('capability', 'in_house_staff', 'regions')]
        values += [row[field] for row in profile['certifications'] for field in ('held', 'expires')]
        self.assertEqual(set(values), {'unknown'})
        self.assertEqual(profile['references']['rows'], [])
        self.assertEqual(profile['confirmed_by'], 'unknown')

    def test_questionnaire_has_one_row_per_item_and_drop_downs(self):
        profile = load_profile()
        book = load_workbook(BytesIO(export_questionnaire(profile)))
        self.assertEqual(book.sheetnames, ['Instructions', 'Disciplines', 'Certifications', 'References'])
        self.assertEqual(book['Disciplines'].max_row - 1, len(profile['disciplines']))
        self.assertEqual(book['Certifications'].max_row - 1, len(profile['certifications']))
        self.assertEqual([cell.value for cell in book['References'][1]], profile['references']['fields'])
        rule = book['Disciplines'].data_validations.dataValidation[0]
        self.assertEqual(rule.formula1, '"' + ','.join(CAPABILITY) + '"')

    def test_round_trip_keeps_answers_and_blank_stays_unknown(self):
        profile = load_profile()
        data = fill(export_questionnaire(profile), {
            ('Disciplines', 2, 3): 'Yes', ('Disciplines', 2, 4): '12', ('Disciplines', 3, 3): None,
            ('Certifications', 2, 3): 'yes', ('Certifications', 2, 4): '2027-06-30',
            ('References', 2, 1): 'Example Utility', ('References', 2, 2): 'Pump station upgrade'})
        imported, errors = import_questionnaire(data, base=deepcopy(profile))
        self.assertEqual(errors, [])
        first, second = imported['disciplines'][:2]
        self.assertEqual((first['capability'], first['in_house_staff']), ('yes', '12'))
        self.assertEqual(second['capability'], 'unknown')
        self.assertEqual(imported['certifications'][0]['held'], 'yes')
        self.assertEqual(imported['references']['rows'][0]['project_title'], 'Pump station upgrade')
        path = Path(self.enterContext(TemporaryDirectory())) / 'profile.yaml'
        path.write_text(dump_profile(imported).replace("capability: 'yes'", 'capability: yes'), encoding='utf-8')
        self.assertEqual(load_profile(path)['disciplines'][0]['capability'], 'yes')  # unquoted yes is not True

    def test_invalid_answers_and_keys_are_reported_not_applied(self):
        profile = load_profile()
        data = fill(export_questionnaire(profile), {('Disciplines', 2, 3): 'maybe', ('Disciplines', 3, 1): 'new_key'})
        imported, errors = import_questionnaire(data, base=deepcopy(profile))
        self.assertEqual(len(errors), 2)
        self.assertIn('capability must be one of', errors[0])
        self.assertIn('unknown key "new_key"', errors[1])
        self.assertEqual(imported['disciplines'][0]['capability'], 'unknown')
