"""Выгрузка одной редакции СПДС из таблиц базы знаний в JSON."""
import argparse
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "knowledge/rules/spds"
YEARS = ("2020", "2026")


def rows(file, year, width):
    column = YEARS.index(year) + 1
    for number, line in enumerate((ROOT / file).read_text(encoding="utf-8").splitlines(), 1):
        if not line.startswith("|") or line.startswith("|---"):
            continue
        fields = [s.strip() for s in line.strip("|").split("|")]
        if len(fields) != width or not all(fields):
            raise ValueError(f"{file}, строка {number}")
        if fields[1:3] == list(YEARS) or fields[column] == "—":
            continue
        yield fields[0], fields[column], *fields[3:]


def profile(year):
    refs = [{"designation": ref, "topic": topic, "dated": bool(re.search(r"-\d{4}$", ref))}
            for topic, ref in rows("references.md", year, 3)]
    checks = [{"id": code, "clause": clause, "when": when, "check": check}
              for code, clause, when, check in rows("checks.md", year, 5)]
    annexes = []
    for topic, value in rows("guide.md", year, 3):
        letter, status = value.split()
        annexes.append({"letter": letter, "topic": topic, "status": {
            "О": "обязательное", "Р": "рекомендуемое", "С": "справочное"}[status]})
    for data, key in [(refs, "designation"), (checks, "id"), (annexes, "letter")]:
        if not data or len(data) != len({item[key] for item in data}):
            raise ValueError(f"Проверьте {key} для {year}")
    guide = (ROOT / "guide.md").read_text(encoding="utf-8")
    source_line, = [line for line in guide.splitlines()
                    if line.startswith("- [") and f"ГОСТ Р 21.101-{year}" in line]
    links = re.findall(r'\]\((https://[^)]+)\)', source_line)
    return {"standard": f"ГОСТ Р 21.101-{year}", "country": "RU", "manual_review": True,
            "as_of": "2026-12-28", "superseded": year == "2020",
            "sources": links,
            "references": refs, "checks": checks, "annexes": annexes}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("year", choices=YEARS)
    print(json.dumps(profile(parser.parse_args().year), ensure_ascii=False, indent=2))
