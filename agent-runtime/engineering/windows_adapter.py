"""Two fixed Windows operations via the private VirtualBox exchange subdirectory."""
import json
import os
from pathlib import Path
import shutil
import time
import uuid


def request(operation, path=None, **params):
    root = Path(os.environ.get("ENGINEERING_EXCHANGE", str(Path.home() / "Обмен"))) / "crm-engineering"
    if not root.is_dir():
        raise RuntimeError("Сначала запустите Windows worker.ps1 в папке обмена")
    folder = root / ("job-" + uuid.uuid4().hex)
    folder.mkdir(mode=0o700)
    try:
        if path is not None:
            shutil.copyfile(path, folder / "input.dwg")
        pending = folder / "request.pending"
        pending.write_text(json.dumps(dict(operation=operation, **params)), encoding="utf-8")
        pending.rename(folder/"request.json")
        deadline = time.monotonic() + 28
        while time.monotonic() < deadline:
            response = folder/"response.json"
            if response.exists():
                result = json.loads(response.read_text(encoding="utf-8-sig"))
                if not result["ok"]:
                    raise RuntimeError(result["error"])
                return result["result"]
            time.sleep(.2)
        raise TimeoutError("Windows worker не ответил за 28 секунд")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def probe():
    return request("status")


def read_dwg(path, offset, count):
    return request("dwg", path, offset=offset, count=count)
