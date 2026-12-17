#!/usr/bin/env python3
"""Тесты извлечения текста из вложений чата (PDF/DOCX/ODT/RTF/XLSX/DXF/картинки).

Запуск из crm/server:  python3 test_attachments_extract.py
"""
from __future__ import annotations

import io
import sys
import unittest
import zipfile
import zlib
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import app as crm  # noqa: E402


def _docx_bytes() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:body>'
        '<w:p><w:r><w:t>Первый абзац документа.</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Ячейка 1</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>Ячейка 2</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
        '<w:p><w:r><w:t>Последний абзац.</w:t></w:r></w:p>'
        '</w:body></w:document>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", xml)
    return buf.getvalue()


def _odt_bytes() -> bytes:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
        'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0">'
        '<office:body><office:text>'
        '<text:h>Заголовок ODT</text:h>'
        '<text:p>Текст параграфа.</text:p>'
        '<table:table><table:table-row><table:table-cell><text:p>A1</text:p></table:table-cell>'
        '<table:table-cell><text:p>B1</text:p></table:table-cell></table:table-row></table:table>'
        '</office:text></office:body></office:document-content>'
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("content.xml", xml)
    return buf.getvalue()


def _xlsx_bytes() -> bytes:
    shared = ('<?xml version="1.0" encoding="UTF-8"?>'
              '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
              '<si><t>Нагрузка</t></si><si><t>Значение</t></si><si><t>Снег</t></si></sst>')
    wb = ('<?xml version="1.0" encoding="UTF-8"?>'
          '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
          'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
          '<sheets><sheet name="Нагрузки" sheetId="1" r:id="rId1"/></sheets></workbook>')
    rels = ('<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="worksheet" Target="worksheets/sheet1.xml"/>'
            '</Relationships>')
    sheet = ('<?xml version="1.0" encoding="UTF-8"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetData>'
             '<row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>1</v></c></row>'
             '<row r="2"><c r="A2" t="s"><v>2</v></c><c r="B2"><v>1.5</v></c></row>'
             '</sheetData></worksheet>')
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("xl/workbook.xml", wb)
        z.writestr("xl/_rels/workbook.xml.rels", rels)
        z.writestr("xl/sharedStrings.xml", shared)
        z.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


class ExtractTests(unittest.TestCase):
    def test_attachment_kinds_include_docs_and_tables(self) -> None:
        for ext in (".pdf", ".docx", ".xlsx", ".dxf", ".dwg", ".png", ".tsv", ".yaml"):
            self.assertIn(ext, crm.CHAT_ATTACH_KINDS)

    def test_docx_paragraphs_and_tables(self) -> None:
        res = crm._extract_file_text("doc.docx", "doc", _docx_bytes())
        t = res["text"]
        self.assertIn("Первый абзац документа.", t)
        self.assertIn("Ячейка 1 | Ячейка 2", t)
        self.assertIn("Последний абзац.", t)
        self.assertIn("DOCX", res["note"])

    def test_odt_paragraphs_and_tables(self) -> None:
        res = crm._extract_file_text("doc.odt", "doc", _odt_bytes())
        t = res["text"]
        self.assertIn("Заголовок ODT", t)
        self.assertIn("Текст параграфа.", t)
        self.assertIn("A1 | B1", t)

    def test_xlsx_sheets_and_values(self) -> None:
        res = crm._extract_file_text("loads.xlsx", "doc", _xlsx_bytes())
        t = res["text"]
        self.assertIn("### Лист: Нагрузки", t)
        self.assertIn("Нагрузка | Значение", t)
        self.assertIn("Снег | 1.5", t)

    def test_rtf_cp1251_and_unicode(self) -> None:
        rtf = (b"{\\rtf1\\ansi\\ansicpg1251\\deff0{\\fonttbl{\\f0 Arial;}}"
               b"\\f0 \\'cf\\'f0\\'e8\\'e2\\'e5\\'f2\\par "
               b"\\u1055?\\u1088?\\u1080?\\u1074?\\u1077?\\u1090?}")
        res = crm._extract_file_text("a.rtf", "doc", rtf)
        self.assertIn("привет", res["text"].lower())
        self.assertIn("Привет", res["text"])

    def test_pdf_literal_and_tj_array(self) -> None:
        content = (b"BT /F1 12 Tf 72 720 Td (Hello PDF) Tj T* "
                   b"[(World) -120 (!) ] TJ ET")
        pdf = (b"%PDF-1.4\n1 0 obj\n<< /Length 80 >>\nstream\n"
               + content + b"\nendstream\nendobj\n%%EOF")
        res = crm._extract_file_text("a.pdf", "doc", pdf)
        self.assertIn("Hello PDF", res["text"])
        self.assertIn("World!", res["text"])
        self.assertIn("PDF", res["note"])

    def test_pdf_flate_stream(self) -> None:
        content = b"BT /F1 14 Tf (Flate text) Tj ET"
        packed = zlib.compress(content)
        pdf = (b"%PDF-1.4\n1 0 obj\n<< /Filter /FlateDecode >>\nstream\n"
               + packed + b"\nendstream\nendobj\n%%EOF")
        res = crm._extract_file_text("packed.pdf", "doc", pdf)
        self.assertIn("Flate text", res["text"])

    def test_pdf_tounicode_cmap(self) -> None:
        cmap = (b"/CIDInit /ProcSet findresource begin\n"
                b"1 beginbfchar\n"
                b"<0001> <041F>\n<0002> <0440>\n<0003> <0438>\n<0004> <0432>\n"
                b"<0005> <0435>\n<0006> <0442>\n"
                b"endbfchar\nend\n")
        content = b"BT /F1 1 Tf <000100020003000400050006> Tj ET"
        pdf = (b"%PDF-1.4\n1 0 obj\n<< >>\nstream\n" + content
               + b"\nendstream\nendobj\n2 0 obj\n<< >>\nstream\n" + cmap
               + b"\nendstream\nendobj\n%%EOF")
        res = crm._extract_file_text("cmap.pdf", "doc", pdf)
        self.assertIn("Привет", res["text"])

    def test_dxf_structure_and_texts(self) -> None:
        pairs = [
            (0, "SECTION"), (2, "TABLES"),
            (0, "LAYER"), (2, "Оси"), (70, 0),
            (0, "ENDTAB"), (0, "ENDSEC"),
            (0, "SECTION"), (2, "ENTITIES"),
            (0, "LINE"), (8, "Оси"), (10, 0), (20, 0), (11, 100), (21, 0),
            (0, "LWPOLYLINE"), (8, "Стены"), (90, 4),
            (0, "TEXT"), (8, "Оси"), (1, "Ось А"), (10, 0), (20, 0),
            (0, "MTEXT"), (8, "Оси"), (1, "Примечание\\Pвторая строка"), (10, 0), (20, 0),
            (0, "ENDSEC"), (0, "EOF"),
        ]
        lines: list[str] = []
        for code, val in pairs:
            lines.append(str(code))
            lines.append(str(val))
        data = "\n".join(lines).encode("utf-8")
        res = crm._extract_file_text("plan.dxf", "cad", data)
        t = res["text"]
        self.assertIn("DXF-чертёж", t)
        self.assertIn("Оси", t)
        self.assertIn("Стены", t)
        self.assertIn("LINE=1", t)
        self.assertIn("LWPOLYLINE=1", t)
        self.assertIn("TEXT=1", t)
        self.assertIn("MTEXT=1", t)
        self.assertIn("Ось А", t)
        self.assertIn("Примечание / вторая строка", t)
        self.assertIn("DXF", res["note"])

    def test_image_note_and_dwg_note(self) -> None:
        from PIL import Image
        buf = io.BytesIO()
        Image.new("RGB", (32, 16), (255, 0, 0)).save(buf, format="PNG")
        res = crm._extract_file_text("red.png", "image", buf.getvalue())
        self.assertEqual(res["text"], "")
        self.assertIn("32×16", res["note"])
        self.assertIn("vision", res["note"])
        res2 = crm._extract_file_text("plan.dwg", "cad", b"AC1027binary")
        self.assertIn("DXF", res2["note"])

    def test_cp1251_text(self) -> None:
        res = crm._extract_file_text("note.txt", "text", "Смета: 100 руб.".encode("cp1251"))
        self.assertIn("Смета: 100 руб.", res["text"])
        self.assertIn("симв.", res["note"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
