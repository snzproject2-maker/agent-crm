"""Исполнение инженерной карточки по её типу, без вызова языковой модели."""
import asyncio
import csv
import hashlib
import io
import json
from pathlib import Path
import tempfile

from engineering_client import invoke

MAX_BYTES = 20 * 1024 * 1024


async def drawing_report(root, source, layer):
    stream = io.BytesIO()
    out = io.TextIOWrapper(stream, encoding="utf-8-sig", newline="")
    writer = csv.writer(out)
    writer.writerow(["handle", "layer", "type", "units", "geometry_json"])
    offset = matches = 0
    dxf = source.suffix == ".dxf"
    while True:
        args = dict(file=source.name, offset=offset, count=50)
        if dxf:
            args["layer"] = layer
        page = await invoke(root, "autocad_dxf" if dxf else "autocad_dwg", args)
        rows = page["rows"]
        for row in rows:
            if layer and row["layer"] != layer:
                continue
            fields = [str(row[key]) for key in ("handle", "layer", "type")]
            # Quoting alone does not prevent spreadsheet formula evaluation.
            fields = ["'" + s if s.lstrip().startswith(("=", "+", "-", "@")) or
                      s.startswith(("\t", "\r", "\n")) else s for s in fields]
            geometry = {k: v for k, v in row.items() if k not in ("handle", "layer", "type")}
            writer.writerow([*fields, page["units"], json.dumps(geometry, ensure_ascii=False)])
            matches += 1
        out.flush()
        if stream.tell() > MAX_BYTES:
            raise ValueError("Таблица больше 20 МиБ. Укажите слой чертежа.")
        offset += len(rows)
        if dxf and page["next_offset"] is None or not dxf and offset >= page["total"]:
            break
        if not rows:
            raise ValueError("Не удалось прочитать следующую страницу чертежа")
    return "objects.csv", stream.getvalue(), f"Прочитано объектов: {matches}."


async def calculate(root, source):
    result = await invoke(root, "lira_calculate", {"file": source.name})
    exchange = (Path.home() / "Обмен" / "crm-engineering").resolve()
    export = (exchange / result["export"]).resolve()
    if not export.is_relative_to(exchange) or export.name != "displacements.xlsx":
        raise ValueError("Неожиданный путь экспорта ВИЗОР")
    with export.open("rb") as f:
        data = f.read(MAX_BYTES + 1)
    if (not data or len(data) > MAX_BYTES or hashlib.sha256(data).hexdigest() != result["xlsx_sha256"]
            or hashlib.sha256(source.read_bytes()).hexdigest() != result["model_sha256"]):
        raise ValueError("Файл расчёта не соответствует экспортированному результату")
    summary = []
    for case, values in result["z_by_load_case"].items():
        low, high = values["minimum"], values["maximum"]
        summary.append(f"Загружение {case}: Z от {low['mm']} мм (узел {low['node']}) "
                       f"до {high['mm']} мм (узел {high['node']}).")
    if not summary:
        raise ValueError("Нет результатов по загружениям")
    return "displacements.xlsx", data, "\n".join(summary)


def execute(crm, task):
    url = f"{crm.base}/api/tasks/{task['id']}"
    claim = crm.s.post(url + "/engineering/claim", timeout=15)
    if claim.status_code == 409:
        return
    claim.raise_for_status()
    job = claim.json()
    fields = {"token": job["token"]}
    files = None
    try:
        response = crm.s.get(url + "/file/source", timeout=30)
        response.raise_for_status()
        with tempfile.TemporaryDirectory(prefix="crm-task-") as root:
            path = Path(root) / ("source" + Path(job["filename"]).suffix.lower())
            path.write_bytes(response.content)
            action = (calculate(root, path) if task["operation"] == "lira"
                      else drawing_report(root, path, job["layer"]))
            name, data, fields["summary"] = asyncio.run(asyncio.wait_for(action, 360))
            files = {"result": (name, data)}
    except Exception as exc:
        fields["error"] = f"Операция прервана: {exc or type(exc).__name__}"
    response = crm.s.post(url + "/engineering/finish", data=fields, files=files, timeout=60)
    response.raise_for_status()
