import asyncio
from pathlib import Path
import tempfile
import unittest

import ezdxf
import ifcopenshell
import ifcopenshell.api
from engineering_client import inspect, invoke


class EngineeringTests(unittest.TestCase):
    def test_tools(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            doc = ezdxf.new()
            doc.units = 4  # millimetres
            line = doc.modelspace().add_line((1, 2), (3001, 2))
            doc.saveas(root/'demo.dxf')
            def call(name, **args):
                return asyncio.run(invoke(root, name, args))
            result = call('autocad_dxf', file='demo.dxf')
            self.assertEqual(result['rows'][0]['handle'], line.dxf.handle)
            self.assertEqual(result['rows'][0]['end'], [3001,2,0])
            self.assertEqual(result['units'].lower(), 'millimeters')
            model = ifcopenshell.file(schema='IFC4')
            run = ifcopenshell.api.run
            run('root.create_entity', model, ifc_class='IfcProject')
            run('unit.assign_unit', model)
            context = run('context.add_context', model, context_type='Model')
            body = run('context.add_context', model, context_type='Model', context_identifier='Body', target_view='MODEL_VIEW', parent=context)
            slab = run('root.create_entity', model, ifc_class='IfcSlab', name='П1')
            rep = run('geometry.add_slab_representation', model, context=body, depth=.20)
            run('geometry.assign_representation', model, product=slab, representation=rep)
            model.write(str(root/'demo.ifc'))
            result = call('sapfir_ifc_slabs', file='demo.ifc', guid=slab.GlobalId)['rows'][0]
            self.assertEqual(result['guid'], slab.GlobalId)
            self.assertAlmostEqual(result['bounds'][1][2]-result['bounds'][0][2], .20)
            (root/'results.csv').write_text('Элемент;Сочетание;N, кН\n1;A;15\n2;B;22\n')
            result = call('lira_result_table', file='results.csv', filters={'Элемент':'2','Сочетание':'B'})
            self.assertEqual(result['rows'], [['2','B','22']])
            self.assertIn('N, кН',result['columns'])
            with self.assertRaises(ValueError):
                call('autocad_dxf', file='../demo.dxf')

    def test_visor_native_xlsx_extrema_after_filter(self):
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as folder:
            data = [["ЗАГР","УЗЕЛ","Z, мм"], ["1 - ЗАГРУЖЕНИЕ 1"],
                    ["\ufeff1","8","-.50"], ["1","9","-1.20"], ["2","8","-4"]]
            xml_rows = []
            for n, row in enumerate(data, 1):
                cells = [f'<c r="{chr(65+i)}{n}" t="inlineStr"><is><t>{v}</t></is></c>'
                         for i, v in enumerate(row)]
                xml_rows.append("<row>" + "".join(cells) + "</row>")
            with ZipFile(Path(folder)/"out.xlsx", "w") as book:
                book.writestr("worksheets/sheet1.xml", '<worksheet xmlns="urn:test"><sheetData>'
                              + "".join(xml_rows) + '</sheetData></worksheet>')
            result = asyncio.run(invoke(folder, "lira_result_table", {
                "file":"out.xlsx","filters":{"ЗАГР":"1"},"count":1,"extrema_column":"Z, мм"}))
            self.assertEqual(result["extrema"]["minimum_row"], ["1","9","-1.20"])
            self.assertEqual(result["extrema"]["matched_rows"], 2)
            self.assertEqual(result["next_offset"], 1)

    def test_foreign_attachment(self):
        result = inspect({'attachment_id':42}, {}, lambda _: self.fail('download called'))
        self.assertFalse(result['ok'])
