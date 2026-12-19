"""Run the installed solver on an isolated model and retain its native export."""
from decimal import Decimal
import fcntl
import hashlib
import os
from pathlib import Path
import secrets
import shutil
import subprocess

from visor_table import rows


def summarize(data):
    table = rows(data)
    headers = next(table)
    required = ("ЗАГР", "УЗЕЛ", "Z, мм")
    if any(headers.count(name) != 1 for name in required):
        raise ValueError("Ожидается однозначная таблица перемещений: ЗАГР, УЗЕЛ, Z, мм")
    load, node, z = [headers.index(name) for name in required]
    cases = {}
    for row in table:
        case = cases.setdefault(row[load], {"rows": 0})
        value = Decimal(row[z].replace(",", "."))
        if not value.is_finite():
            raise ValueError("Неконечное перемещение в экспорте")
        point = {"mm": str(value), "node": row[node]}
        if "minimum" not in case or value < Decimal(case["minimum"]["mm"]):
            case["minimum"] = point
        if "maximum" not in case or value > Decimal(case["maximum"]["mm"]):
            case["maximum"] = point
        case["rows"] += 1
    if not cases:
        raise ValueError("Пустая таблица перемещений")
    return cases


def run(source):
    root = Path.home() / "Обмен" / "crm-engineering"
    if not root.is_dir():
        raise RuntimeError("Отсутствует папка обмена с ВМ")
    with (root / "visor.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("ВИЗОР занят другим расчётом") from None
        job = "".join(secrets.choice("23456789") for _ in range(10))
        folder = root / job
        folder.mkdir(mode=0o700)
        model = folder / (job + ".lir")
        shutil.copyfile(source, model)
        result = subprocess.run(["/usr/bin/python3", str(Path(__file__).with_name("visor_desktop.py")), str(folder)],
                                env={**os.environ, "DISPLAY": ":0"}, capture_output=True, text=True, timeout=270)
        if result.returncode:
            raise RuntimeError(result.stderr.strip()[-500:])
        output = folder / "displacements.xlsx"
        if output.stat().st_size > 20 * 1024 * 1024:
            raise ValueError("Экспорт больше 20 МиБ")
        data = output.read_bytes()
        return {"job": job, "model_sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                "export": f"{job}/displacements.xlsx", "xlsx_sha256": hashlib.sha256(data).hexdigest(),
                "z_by_load_case": summarize(data)}
