"""Copy SQLite consistently with its immutable chat uploads and session key."""
import argparse
from contextlib import closing
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def manifest(root):
    return {str(p.relative_to(root)): digest(p) for p in sorted(root.rglob("*"))
            if p.is_file() and p != root / "manifest.json"}


def copy(source, destination, restoring=False):
    source = source.resolve(strict=True)
    destination = destination.resolve()
    if destination.exists() or destination.is_relative_to(source):
        raise ValueError("Нужен новый каталог за пределами источника")
    if restoring and manifest(source) != json.loads((source / "manifest.json").read_text()):
        raise ValueError("Контрольные суммы снимка не совпадают")
    destination.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "data"
        stage.mkdir(mode=0o700)
        with closing(sqlite3.connect((source / "crm.db").as_uri()+"?mode=ro", uri=True)) as live, closing(sqlite3.connect(stage / "crm.db")) as saved:
            live.backup(saved)
            if saved.execute("PRAGMA integrity_check").fetchone() != ("ok",):
                raise ValueError("Ошибка целостности базы")
            for (name,) in saved.execute("SELECT DISTINCT stored_name FROM chat_attachments"):
                if not name or Path(name).name != name:
                    raise ValueError("Некорректное имя вложения")
                folder = stage / "uploads/chat"
                folder.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source / "uploads/chat" / name, folder / name)
        shutil.copy2(source / "secret.key", stage / "secret.key")
        if not restoring:
            (stage / "manifest.json").write_text(json.dumps(manifest(stage), indent=2))
        stage.rename(destination)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["backup", "restore"])
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    dest = args.destination
    if args.action == "backup":
        dest = dest / datetime.now().strftime("crm-%Y%m%d-%H%M%S-%f")
    print(copy(args.source, dest, restoring=args.action == "restore"))
