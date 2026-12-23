"""Engineering MCP. Its root is selected by the caller, never by the model."""
import csv
import hashlib
import os
from itertools import islice
import io
import json
from pathlib import Path

from mcp.server.fastmcp import FastMCP

server = FastMCP("Engineering")
ROOT = Path(os.environ["ENGINEERING_ROOT"]).resolve(strict=True)


def asset(name, suffix):
    path = ROOT / name
    if Path(name).name != name or path.is_symlink() or path.suffix.lower() != suffix:
        raise ValueError("Недопустимый файл")
    if not path.is_file() or path.stat().st_size > 20 * 1024 * 1024:
        raise ValueError("Файл отсутствует или превышает 20 МиБ")
    return path


def page(offset, count):
    if offset < 0 or not 1 <= count <= 50:
        raise ValueError("offset >= 0, count от 1 до 50")


@server.tool()
def autocad_dxf(file: str, offset: int = 0, count: int = 20, layer: str = "") -> dict:
    """Прочитать объекты пространства модели DXF с координатами и исходными handle."""
    import ezdxf
    from ezdxf import units
    page(offset, count)
    doc = ezdxf.readfile(asset(file, ".dxf"))
    entities = (e for e in doc.modelspace() if not layer or e.dxf.layer == layer)
    rows = [entity_record(e) for e in islice(entities, offset, offset + count + 1)]
    return dict(file=file, units=units.unit_name(doc.units), rows=rows[:count],
                next_offset=offset+count if len(rows)>count else None)


def entity_record(e):
    row = dict(handle=e.dxf.handle, layer=e.dxf.layer, type=e.dxftype())
    for k in ("start", "end", "center", "insert", "radius", "text", "name", "defpoint"):
        if e.dxf.hasattr(k):
            v = e.dxf.get(k)
            row[k] = v if isinstance(v, (str, int, float)) else list(v)
    if e.dxftype() == "LWPOLYLINE":
        row.update(vertices=list(islice(e.get_points("xyb"), 100)), total_vertices=len(e),
                   closed=e.closed, coordinates="OCS", elevation=e.dxf.elevation,
                   extrusion=list(e.dxf.extrusion))
    return row


def report_rows(file, layer):
    if file.lower().endswith(".dxf"):
        import ezdxf
        from ezdxf import units
        doc = ezdxf.readfile(asset(file, ".dxf"))
        unit = units.unit_name(doc.units)
        for entity in doc.modelspace():
            if not layer or entity.dxf.layer == layer:
                yield entity_record(entity), unit
    else:
        offset = 0
        while True:
            page = autocad_dwg(file, offset=offset, count=50)
            for row in page["rows"]:
                if not layer or row["layer"] == layer:
                    yield row, page["units"]
            offset += len(page["rows"])
            if offset >= page["total"]:
                break
            if not page["rows"]:
                raise ValueError("Не удалось прочитать следующую страницу DWG")


@server.tool()
def autocad_export_objects(file: str, layer: str = "") -> dict:
    """Сохранить таблицу объектов DXF/DWG в каталог текущей задачи."""
    path = ROOT / "objects.csv"
    count = 0
    with path.open("x", newline="", encoding="utf-8-sig") as out:
        writer = csv.writer(out)
        writer.writerow(["handle", "layer", "type", "units", "geometry_json"])
        for row, units in report_rows(file, layer):
            fields = [str(row[key]) for key in ("handle", "layer", "type")]
            # Prevent cell formulas when the CSV is opened in a spreadsheet.
            fields = ["'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or
                      value.startswith(("\t", "\r", "\n")) else value for value in fields]
            geometry = {k: v for k, v in row.items() if k not in ("handle", "layer", "type")}
            writer.writerow([*fields, units, json.dumps(geometry, ensure_ascii=False)])
            count += 1
            if out.tell() > 20 * 1024 * 1024:
                raise ValueError("Таблица больше 20 МиБ. Укажите слой чертежа.")
    return {"rows": count}


@server.tool()
def sapfir_ifc_slabs(file: str, offset: int = 0, count: int = 20, guid: str = "") -> dict:
    """Прочитать плиты IFC. По GlobalId вернуть геометрию в мировых координатах, метры."""
    import ifcopenshell
    import ifcopenshell.geom as geom
    from ifcopenshell.util.element import get_container, get_materials
    page(offset, count)
    source = asset(file, ".ifc")
    model = ifcopenshell.open(str(source))
    slabs = [model.by_guid(guid)] if guid else model.by_type("IfcSlab")
    rows = []
    for e in slabs[offset:offset+count]:
        if not e or not e.is_a("IfcSlab"):
            raise ValueError("GlobalId не принадлежит плите")
        storey = get_container(e)
        row = dict(guid=e.GlobalId, name=e.Name, storey=storey.Name if storey else None,
                   materials=[m.Name for m in get_materials(e)])
        if guid:
            # IFC describes connections. Bearing conditions need explicit analytical evidence.
            row["connections"] = [
                {"relation":rel.is_a(), "element":other.GlobalId, "class":other.is_a()}
                for attr, end in (("ConnectedTo","RelatedElement"), ("ConnectedFrom","RelatingElement"))
                for rel in getattr(e, attr, ())
                if (other := getattr(rel, end, None)) is not None
            ][:100]
            settings = geom.settings()
            settings.set("use-world-coords", True)
            shape = geom.create_shape(settings, e)
            vertices = shape.geometry.verts
            faces = shape.geometry.faces
            row.update(mesh_units="m", vertex_count=len(vertices)//3, triangle_count=len(faces)//3,
                       bounds=[[f(vertices[i::3]) for i in range(3)] for f in (min,max)])
            if len(vertices)<=1500 and len(faces)<=3000:
                row.update(vertices_xyz=list(vertices), triangle_indices=list(faces))
        rows.append(row)
    return dict(file=file, sha256=hashlib.sha256(source.read_bytes()).hexdigest(), schema=model.schema, rows=rows,
                next_offset=offset+count if offset+count<len(slabs) else None)


@server.tool()
def lira_result_table(file: str, offset: int = 0, count: int = 20,
                      filters: dict[str, str] | None = None, extrema_column: str = "") -> dict:
    """Читать CSV или XLSX ВИЗОР. extrema_column — минимум и максимум среди всех строк после фильтра. Сохраняет заголовки, единицы и строки как в источнике."""
    page(offset, count)
    suffix = Path(file).suffix.lower()
    if suffix not in (".csv", ".xlsx"):
        raise ValueError("Ожидается CSV или XLSX ВИЗОР")
    source = asset(file, suffix).read_bytes()
    if suffix == ".xlsx":
        from visor_table import rows as visor_rows
        reader = visor_rows(source)
    else:
        try:
            text = source.decode("utf-16" if source.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
        except UnicodeDecodeError:
            text = source.decode("cp1251")
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=";,\t")
        reader = csv.reader(io.StringIO(text), dialect)
    headers = next(reader)
    fields = filters or {}
    if any(headers.count(key) != 1 for key in fields):
        raise ValueError("Неизвестный фильтр. Доступные столбцы: " + repr(headers))
    indices = [(headers.index(key), value) for key,value in fields.items()]
    matched = (row for row in reader if all(i < len(row) and row[i] == v for i,v in indices))
    extrema = {}
    if extrema_column:
        from decimal import Decimal
        if headers.count(extrema_column) != 1:
            raise ValueError("Неизвестный столбец экстремума. Повтори вызов с точным названием из " + repr(headers))
        i = headers.index(extrema_column)
        low = high = None
        rows = []
        n = 0
        for row in matched:
            value = Decimal(row[i].replace(",", "."))
            if not value.is_finite():
                raise ValueError("Неконечное значение в таблице")
            if low is None or value < low:
                low, extrema["minimum_row"] = value, row
            if high is None or value > high:
                high, extrema["maximum_row"] = value, row
            if offset <= n <= offset+count:
                rows.append(row)
            n += 1
        extrema.update(column=extrema_column, matched_rows=n)
    else:
        rows = list(islice(matched, offset, offset+count+1))
    return dict(file=file, sha256=hashlib.sha256(source).hexdigest(), columns=headers,
                rows=rows[:count], next_offset=offset+count if len(rows)>count else None,
                extrema=extrema, source=f"{suffix[1:]} export; units and load case as supplied")


@server.tool()
def autocad_dwg(file: str, offset: int = 0, count: int = 20) -> dict:
    """Прочитать копию DWG через ObjectDBX AutoCAD 2025 в Windows-ВМ."""
    import windows_adapter
    page(offset, count)
    return windows_adapter.read_dwg(asset(file, ".dwg"), offset, count)


@server.tool()
def windows_cad_status() -> dict:
    """Проверить регистрацию COM ЛИРА и AutoCAD в интерактивном сеансе Windows."""
    import windows_adapter
    return windows_adapter.probe()


@server.tool()
def lira_calculate(file: str) -> dict:
    """Запустить расчёт отдельной копии .lir в ВИЗОР и экспортировать перемещения."""
    from lira_solver import run
    return run(asset(file, ".lir"))


if __name__ == "__main__":
    server.run(transport="stdio")
