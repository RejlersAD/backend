from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pymupdf
from django.test import SimpleTestCase
from openpyxl import load_workbook

from . import scope_clouds
from .engine import apply_scope_clouds
from .excel_export import export_project_to_xlsx
from .models import ValveMTOProject, ValveMTORow
from .views import ValveMTOProjectViewSet, ValveMTOLegendViewSet


def export_table(sheet):
    """Read the data table independently of the preceding project header."""
    rows = sheet.iter_rows(values_only=True)
    headers = next(row for row in rows if 'SIZE (NB)' in row)
    return headers, [dict(zip(headers, row)) for row in rows]


class ValveMTODataTests(SimpleTestCase):
    def test_size_nb_is_derived_only_from_explicit_quoted_line_prefix(self):
        from .specification_lookup import size_nb_from_line_number, enrich_specifications
        for line, expected in [
            ('4"-PL-DC3N-8198-P', '4"'),
            ('1/2"-CD-AC3N-8052', '1/2"'),
            ('1-1/2"-PL-DC3N-8198-P', '1-1/2"'),
            ('1 1/2\u2033\u2013PL\u2013DC3N\u20138198-P', '1 1/2"'),
            ('604-LFG-3-AC2GA0-2012', ''),
            ('DN100-PL-DC3N-8198-P', ''),
        ]:
            self.assertEqual(size_nb_from_line_number(line), expected)
        row = enrich_specifications({'line_number': '4"-PL-DC3N-8198-P', 'size_1': '2"'}, {})
        self.assertEqual(row['size_1'], '2"')

    def test_server_export_fills_blank_size_from_line_number(self):
        row = ValveMTORow(line_number='4"-PL-DC3N-8198-P', size_primary='', area='Field')
        rows = MagicMock()
        rows.all.return_value = [row]
        wb = load_workbook(BytesIO(export_project_to_xlsx(SimpleNamespace(rows=rows, project_name='Export regression fixture'))))
        exported = export_table(wb['FIELD'])[1][0]
        self.assertEqual(exported['SIZE (NB)'], '4"')

    def test_explicit_specifications_fill_only_exact_class_and_source_area_mappings(self):
        from .specification_lookup import load_specification_lookups, enrich_specifications
        legend = SimpleNamespace(definition={'fields': [
            {'key': 'spec', 'lookup': {'AC3N': {'pms_class': 'CARBON STEEL', 'rating': '150', 'facing': 'RF'}}},
            {'key': 'area', 'lookup': {'2"-CD-AC3N-8052': 'FIELD'}},
        ]})
        with patch('apps.valve_mto.models.ValveMTOLegend.objects.filter', return_value=[legend]) as query:
            lookups = load_specification_lookups(10)
        self.assertEqual(query.call_args.kwargs['created_by_id'], 10)
        row = enrich_specifications({'line_number': '2"-CD-AC3N-8052'}, lookups)
        self.assertEqual((row['pms_class'], row['rating'], row['facing'], row['tab']),
                         ('CARBON STEEL', '150', 'RF', 'field'))
        self.assertEqual(row['size_1'], '2"')
        unsupported = enrich_specifications({'line_number': '2"-CD-ACSN-8052'}, lookups)
        self.assertNotIn('pms_class', unsupported)
        self.assertNotIn('area', unsupported)

    def test_installation_lookup_never_replaces_the_drawing_title(self):
        from .specification_lookup import enrich_specifications
        title = 'PIPING AND INSTRUMENTATION DIAGRAM AA PRODUCTION PLATFORM MPFM'
        row = enrich_specifications(
            {'area': title, 'pid_number': 'PJ6-EXD-AAP-BQDA-0001'},
            {'area': {'PJ6-EXD-AAP-BQDA-0001': 'FIELD'}},
        )
        self.assertEqual(row['area'], title)
        self.assertEqual(row['tab'], 'field')

    def test_long_drawing_title_round_trips_and_exports_using_independent_tab(self):
        from .serializers import ValveMTORowSerializer
        title = 'PIPING AND INSTRUMENTATION DIAGRAM AA PRODUCTION PLATFORM MPFM'
        data = ValveMTORowSerializer(data={'area': title, 'tab': 'island'}, partial=True)
        self.assertTrue(data.is_valid(), data.errors)
        row = ValveMTORow(**data.validated_data)
        rows = MagicMock()
        rows.all.return_value = [row]
        wb = load_workbook(BytesIO(export_project_to_xlsx(SimpleNamespace(rows=rows, project_name='Export regression fixture'))))
        exported = export_table(wb['ISLAND'])[1][0]
        self.assertEqual(exported['Area'], title)
        self.assertEqual(export_table(wb['FIELD'])[1], [])
        self.assertEqual(wb['ISLAND']['A3'].value, 'PROJECT')
        self.assertEqual(wb['ISLAND']['B3'].value, 'Export regression fixture')

    def test_conflicting_active_project_lookup_is_explicit_not_last_writer_wins(self):
        from .specification_lookup import load_specification_lookups
        legends = [SimpleNamespace(definition={'fields': [{'key': 'spec', 'lookup': {'AC3N': value}}]})
                   for value in ('CARBON STEEL', 'STAINLESS STEEL')]
        with patch('apps.valve_mto.models.ValveMTOLegend.objects.filter', return_value=legends):
            with self.assertRaisesRegex(ValueError, 'Conflicting active legend'):
                load_specification_lookups(10)

    def test_conflicting_row_specification_is_preserved_and_flagged(self):
        from .specification_lookup import enrich_specifications
        row = enrich_specifications({'piping_class': 'AC3N', 'rating': '300'}, {'rating': {'AC3N': '150'}})
        self.assertEqual(row['rating'], '300')
        self.assertEqual(row['confidence'], 'LOW')
        self.assertIn('CONFLICTS WITH ACTIVE PMS', row['remarks'])

    def test_workbook_actions_have_explicit_module_permissions(self):
        from apps.rbac.action_policy import operation_action
        for action_name, expected in [('workbook_preview', 'read'), ('workbook_import', 'update')]:
            options = getattr(ValveMTOLegendViewSet, action_name).kwargs
            view = ValveMTOLegendViewSet(permission_action=options['permission_action'])
            self.assertEqual(operation_action(SimpleNamespace(method='POST'), view), expected)

    def test_bulk_save_and_serializer_preserve_extraction_columns(self):
        project = ValveMTOProject(project_name='Regression fixture')
        created = []
        queryset = MagicMock()
        queryset.__iter__.side_effect = lambda: iter(created)
        fields = {
            'tag_number': 'HV-101', 'valve_type': 'GATE', 'pms_class': 'CARBON STEEL',
            'piping_class': 'AC2GA0', 'pid_number': 'PJ6-EXD-AAP-BQDA-0001',
            'line_number': '604-LFG-3-AC2GA0-2012', 'rating': '150', 'facing': 'RF',
            'unit': 'NOS', 'confidence': 'HIGH', 'location_hint': 'D-7',
            'area': 'Field', 'qty_field': 1, 'qty_island': 0, 'qty_observed': 1,
        }
        view = ValveMTOProjectViewSet()
        locked = MagicMock()
        locked.get.return_value = project
        with patch.object(view, 'get_object', return_value=project), \
                patch.object(ValveMTOProject.objects, 'select_for_update', return_value=locked) as lock, \
                patch.object(type(project.rows), 'all', return_value=queryset), \
                patch.object(ValveMTORow.objects, 'bulk_create', side_effect=lambda rows: created.extend(rows)), \
                patch.object(project, 'save'), \
                patch('apps.valve_mto.views.transaction.atomic'):
            response = view.save_rows(SimpleNamespace(data={'rows': [fields]}))
        self.assertEqual(response.status_code, 200)
        lock.assert_called_once_with()
        locked.get.assert_called_once_with(pk=project.pk)
        self.assertEqual(response.data['row_count'], 1)
        for key, value in fields.items():
            self.assertEqual(response.data['rows'][0][key], value, key)

    def test_server_export_keeps_drawing_line_and_material_fields_distinct(self):
        row = ValveMTORow(
            piping_class='AC2GA0', pms_class='CARBON STEEL',
            pid_number='PJ6-EXD-AAP-BQDA-0001', line_number='604-LFG-3-AC2GA0-2012',
            facing='RF', confidence='HIGH', location_hint='D-7', area='Field', unit='NOS',
            size_primary='2"', size_secondary_2='1"', line_list_ref='Legacy line list',
        )
        rows = MagicMock()
        rows.all.return_value = [row]
        workbook = load_workbook(BytesIO(export_project_to_xlsx(SimpleNamespace(rows=rows, project_name='Export regression fixture'))))
        headers, exported_rows = export_table(workbook['FIELD'])
        exported = exported_rows[0]
        self.assertEqual(exported['P&ID Number'], row.pid_number)
        self.assertEqual(exported['Line Number'], row.line_number)
        self.assertEqual(exported['Piping Class'], 'AC2GA0')
        self.assertEqual(exported['PMS Class'], 'CARBON STEEL')
        self.assertEqual(exported['Facing'], 'RF')
        self.assertEqual(exported['Confidence'], 'HIGH')
        self.assertEqual(exported['Location'], 'D-7')
        self.assertEqual(exported['Unit'], 'NOS')
        self.assertEqual(exported['SIZE (NB)'], '2"')
        for sheet in workbook:
            labels, _ = export_table(sheet)
            self.assertIn('SIZE (NB)', labels)
            for removed in ('Size 1', 'Size 2', 'Line List Ref'):
                self.assertNotIn(removed, labels)
        self.assertEqual(row.size_secondary_2, '1"')
        self.assertEqual(row.line_list_ref, 'Legacy line list')

    def test_invalid_observed_quantities_are_rejected_before_replacing_existing_rows(self):
        project = ValveMTOProject(project_name='Existing review data')
        view = ValveMTOProjectViewSet()
        for value in (-1, 1.5, 'invalid'):
            with self.subTest(value=value), \
                    patch.object(view, 'get_object', return_value=project), \
                    patch.object(type(project.rows), 'all') as existing:
                response = view.save_rows(SimpleNamespace(data={'rows': [{'qty_observed': value}]}))
            self.assertEqual(response.status_code, 400)
            self.assertIn('observed quantity', response.data['error'])
            existing.assert_not_called()

    def test_unassigned_local_matches_are_exported_with_observed_count(self):
        row = ValveMTORow(valve_type='BALL VALVE', qty_observed=1, confidence='LOW', location_hint='Page 1')
        rows = MagicMock()
        rows.all.return_value = [row]
        workbook = load_workbook(BytesIO(export_project_to_xlsx(SimpleNamespace(rows=rows, project_name='Export regression fixture'))))
        sheet = workbook['UNASSIGNED REVIEW']
        exported = export_table(sheet)[1][0]
        self.assertEqual(exported['Observed Qty (Review)'], 1)
        self.assertEqual(exported['Type'], 'BALL VALVE')


class ScopeCloudTests(SimpleTestCase):
    RED, BLUE = (1, 0, 0), (0, 0, 1)

    def _cloud(self, page, x0, y0, x1, y1, colour=RED):
        """A closed chain of 20 pt arcs bulging outwards."""
        corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
        for (ax, ay), (bx, by) in zip(corners, corners[1:]):
            steps = max(1, round((abs(bx - ax) + abs(by - ay)) / 20))
            dx, dy = (bx - ax) / steps, (by - ay) / steps
            for i in range(steps):
                a = pymupdf.Point(ax + dx * i, ay + dy * i)
                out = pymupdf.Point(dy * .4, -dx * .4)
                step = pymupdf.Point(dx, dy)
                page.draw_bezier(a, a + step * .2 + out, a + step * .8 + out, a + step, color=colour)

    def _doc(self):
        doc = pymupdf.open()
        page = doc.new_page(width=1200, height=800)
        self._cloud(page, 100, 100, 300, 200)              # tie-in: new valves
        page.insert_text((120, 130), 'TP-001')
        self._cloud(page, 500, 100, 600, 160)              # isolation point: existing valve
        page.insert_text((510, 120), 'IP-239')
        self._cloud(page, 100, 400, 400, 600, self.BLUE)   # revision cloud: not scope
        self._cloud(page, 700, 500, 760, 560)              # only a note reference
        page.insert_text((705, 520), 'NOTE 5', fontsize=8)
        page.insert_text((1000, 50), '5. EXISTING VALVE SHALL BE CLOSED', fontsize=8)
        self._cloud(page, 1000, 300, 1100, 360)            # legend, right of the drawing area
        doc.new_page(width=1200, height=800).insert_text((900, 400), 'P&ID LEGENDS AND SYMBOLS')  # a reference only
        doc.new_page(width=1200, height=800).insert_text((900, 750), 'LEGENDS AND SYMBOLS')
        return doc

    def test_only_the_red_clouds_in_the_drawing_area_are_scope(self):
        doc = self._doc()
        sheet = scope_clouds.read_sheet(doc[0])
        at = lambda x, y: sheet.status((x - 5, y - 5, x + 5, y + 5))
        self.assertEqual(scope_clouds.count_clouds(doc[0]), 3)
        self.assertEqual(at(250, 170), 'new')
        self.assertEqual(at(560, 140), 'existing')
        self.assertEqual(at(740, 545), 'existing')  # only a NOTE that says the valve shall be closed
        self.assertIsNone(scope_clouds.read_sheet(doc[1]))
        for x, y in ((250, 500), (400, 150), (1050, 330), (50, 50)):
            self.assertEqual(at(x, y), 'outside', (x, y))

    def test_cloud_round_rotated_sheet_is_read_as_displayed(self):
        doc = self._doc()
        doc[0].set_rotation(180)
        self._cloud(doc[0], 500, 300, 700, 400)
        sheet = scope_clouds.read_sheet(doc[0])
        self.assertEqual(sheet.status((590, 440, 610, 460)), 'new')

    def test_project_scope_orders_only_new_manual_valves_inside_the_clouds(self):
        def row(place, **values):
            return ValveMTORow(**{'category': 'manual', 'qty_observed': 1, 'location_hint': place,
                                  'scope_status': 'new-in-scope', 'qty_island': 0, 'qty_field': 0,
                                  'qty_combined': 0, **values})
        rows = [row('Page 1 [240.0, 160.0, 260.0, 180.0] pt'),
                row('Page 1 [240.0, 160.0, 260.0, 180.0] pt', category='control'),
                row('Page 1 [550.0, 130.0, 570.0, 150.0] pt', qty_field=1, qty_combined=1),
                row('Page 1 [390.0, 140.0, 410.0, 160.0] pt', qty_field=1, qty_combined=1, remarks='NC'),
                row('Page 2 [390.0, 140.0, 410.0, 160.0] pt', qty_field=1, qty_combined=1),
                row('Page 3 [390.0, 140.0, 410.0, 160.0] pt', qty_field=1, qty_combined=1),
                row('')]
        detail, warnings = apply_scope_clouds(self._doc(), rows)
        self.assertEqual([r.qty_combined for r in rows], [1, 0, 0, 0, 1, 0, 0])
        self.assertEqual([r.scope_status for r in rows], ['new-in-scope', 'new-in-scope', 'existing-reused',
                                                          'existing-outside', 'new-in-scope', 'existing-outside',
                                                          'new-in-scope'])
        self.assertEqual(rows[3].remarks, 'NC; OUTSIDE SCOPE CLOUD - NOT ORDERED')
        self.assertIn('WHOLE SHEET', rows[4].remarks)
        self.assertIn('LEGEND', rows[5].remarks)
        self.assertIn('CONFIRM', rows[6].remarks)
        self.assertIn('3 in scope', detail)
        self.assertIn('sheet(s) 2', warnings[0])

    def test_drawing_without_scope_clouds_is_left_alone(self):
        doc = pymupdf.open()
        doc.new_page()
        row = ValveMTORow(qty_field=2, qty_combined=2, scope_status='new-in-scope')
        _detail, warnings = apply_scope_clouds(doc, [row])
        self.assertEqual((row.qty_combined, row.remarks or ''), (2, ''))
        self.assertTrue(warnings)
