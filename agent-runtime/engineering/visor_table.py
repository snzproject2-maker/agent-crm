"""Однолистовый табличный экспорт ВИЗОР-САПР 2024 (inlineStr и числа)."""
import io
import re
from zipfile import ZipFile
from xml.etree import ElementTree as ET


def rows(source):
    with ZipFile(io.BytesIO(source)) as book:
        name = "worksheets/sheet1.xml"
        if name not in book.namelist():
            raise ValueError("Ожидается табличный экспорт ВИЗОР-САПР 2024; для обычной книги используйте CSV")
        if book.getinfo(name).file_size > 32 * 1024 * 1024:
            raise ValueError("Лист больше 32 МиБ")
        if any(re.fullmatch(r"worksheets/sheet(?!1\.)\d+\.xml", n) for n in book.namelist()):
            raise ValueError("Выберите одну таблицу при экспорте")
        with book.open(name) as stream:
            for _, row in ET.iterparse(stream, events=("end",)):
                if not row.tag.endswith("}row"):
                    continue
                values = []
                for cell in row.findall("{*}c"):
                    ref = re.fullmatch(r"([A-Z]{1,3})\d+", cell.get("r", ""))
                    if not ref or cell.find("{*}f") is not None:
                        raise ValueError("Ожидается ячейка экспортированной таблицы без формул")
                    col = 0
                    for letter in ref[1]:
                        col = col * 26 + ord(letter) - 64
                    if not len(values) < col <= 512:
                        raise ValueError("Неподдерживаемая последовательность столбцов")
                    kind = cell.get("t", "n")
                    if kind == "inlineStr":
                        val = "".join(n.text or "" for n in cell.findall(".//{*}t"))
                    elif kind == "n":
                        val = cell.findtext("{*}v", "")
                    else:
                        raise ValueError("Неподдерживаемый тип ячейки: " + kind)
                    values.extend([""] * (col - len(values) - 1))
                    values.append(val.lstrip("\ufeff"))
                row.clear()
                # ВИЗОР вставляет одноклеточные строки-разделители загружений.
                if len(values) == 1 and re.match(r"^\d+\s*-\s*\ufeff?ЗАГРУЖЕНИЕ\b", values[0], re.I):
                    continue
                if values:
                    yield values
