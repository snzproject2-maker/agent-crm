"""Исполнение инженерной карточки по её типу, без вызова языковой модели."""
import asyncio
import hashlib
from pathlib import Path
import tempfile

from engineering_client import invoke
from revision_audit import audit
import remarks_check

MAX_BYTES = 20 * 1024 * 1024


async def drawing_report(root, source, layer):
    result = await invoke(root, "autocad_export_objects", {"file": source.name, "layer": layer})
    return "objects.csv", (Path(root) / "objects.csv").read_bytes(), f"Прочитано объектов: {result['rows']}."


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
            if task["operation"] == "remarks":
                name, data, fields["summary"] = remarks_check.audit(Path(root), path)
            elif task["operation"] == "revisions":
                name, data, fields["summary"] = audit(Path(root), path)
            else:
                action = (calculate(root, path) if task["operation"] == "lira"
                          else drawing_report(root, path, job["layer"]))
                name, data, fields["summary"] = asyncio.run(asyncio.wait_for(action, 360))
            if len(data) > MAX_BYTES:
                raise ValueError("Результат превышает предел CRM 20 МиБ")
            files = {"result": (name, data)}
    except Exception as exc:
        fields["error"] = f"Операция прервана: {exc or type(exc).__name__}"
    response = crm.s.post(url + "/engineering/finish", data=fields, files=files, timeout=60)
    response.raise_for_status()
