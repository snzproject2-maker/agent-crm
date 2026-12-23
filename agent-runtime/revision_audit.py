"""Сверка альбомов КМ и АПС по реестру комплекта и исходным PDF."""
import argparse
from collections import defaultdict
import csv
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
from zipfile import ZipFile, ZIP_DEFLATED

REGISTER = "Реестр файлов.csv"
TABLE = "Ведомость редакций.csv"
QUESTIONS = "Запрос ГИП.txt"
PAGES = "Первые листы.pdf"
SHEETS = "Сопоставление страниц.csv"
SECTIONS = {"КМ", "АПС"}
LIMIT = 20 * 1024 * 1024


def scoped(path):
    parts = PurePosixPath(path).parts
    return (len(parts) >= 3 and parts[:1] == ("Материалы",) and parts[1] in SECTIONS
            and parts[-1].lower().endswith(".pdf"))


def pack(root, target):
    with ZipFile(target, "x", compression=ZIP_DEFLATED) as z:
        z.write(root / REGISTER, REGISTER)
        for path in sorted((root / "Материалы").rglob("*")):
            name = path.relative_to(root).as_posix()
            if scoped(name) and path.is_file():
                z.write(path, name)
    if target.stat().st_size > LIMIT:
        raise ValueError("Размер ZIP превышает лимит загрузки CRM 20 МиБ")


def command(*args, timeout=30):
    return subprocess.run(args, check=True, timeout=timeout, capture_output=True).stdout


def classify(name, text):
    for evidence in (text, PurePosixPath(name).name):
        if re.search(r"прачеч|прачка", evidence, re.I):
            return "Прачечная"
        if re.search(r"гараж", evidence, re.I):
            return "Гараж со складом"
    return "Здание не установлено"


def csv_bytes(rows):
    out = io.StringIO()
    csv.writer(out, delimiter=";").writerows(rows)
    return out.getvalue().encode("utf-8-sig")


def audit(root, source):
    rows = [["Раздел", "Здание", "Исходный PDF", "Том папки", "Том титула", "Шифр титула",
             "Тип первой страницы", "Страниц", "Страница в приложении", "SHA-256", "Замечания"]]
    groups = defaultdict(list)
    copies = defaultdict(list)
    fingerprints = defaultdict(list)
    covers = []
    issues = []
    with ZipFile(source) as z:
        infos = z.infolist()
        if len(infos) > 250 or sum(i.file_size for i in infos) > 100 * 1024**2:
            raise ValueError("Превышен предел объёма распакованного комплекта")
        if len(infos) != len(set(z.namelist())):
            raise ValueError("Повтор пути в ZIP")
        with z.open(REGISTER) as stream:
            reader = csv.DictReader(io.TextIOWrapper(stream, encoding="utf-8-sig"), delimiter=";")
            if not {"Путь в комплекте", "Раздел", "SHA-256", "Страниц PDF"}.issubset(reader.fieldnames or []):
                raise ValueError("Нужен реестр комплекта с путями, марками, числом страниц и SHA-256")
            manifest = {}
            for row in reader:
                path = row["Путь в комплекте"].replace("\\", "/")
                if row["Раздел"] in SECTIONS and path.lower().endswith(".pdf"):
                    if path in manifest:
                        raise ValueError("Повтор пути в реестре: " + path)
                    manifest[path] = row
        available = {n for n in z.namelist() if scoped(n) or n in manifest}
        missing = sorted(manifest.keys() - available)
        issues.extend("Отсутствует PDF из реестра: " + n for n in missing)
        for i, name in enumerate(sorted(available), 1):
            reg = manifest.get(name)
            section = reg["Раздел"] if reg else PurePosixPath(name).parts[1]
            notices = []
            data = z.read(name)
            digest = hashlib.sha256(data).hexdigest()
            if not reg:
                notices.append("Файл вне реестра")
            elif digest.lower() != reg["SHA-256"].strip().lower():
                notices.append("SHA-256 отличается от реестра")
            path = root / f"album{i}.pdf"
            path.write_bytes(data)
            info = command("pdfinfo", path).decode(errors="replace")
            count = int(re.search(r"(?m)^Pages:\s*(\d+)", info)[1])
            if count > 150 or sum(map(len, fingerprints.values())) + count > 450:
                raise ValueError("Комплект превышает предел проверки страниц")
            if reg and str(count) != reg["Страниц PDF"].strip():
                notices.append("Число страниц отличается от реестра")
            text = command("pdftotext", "-f", "1", "-l", "1", "-layout", path, "-").decode(errors="replace")
            title = bool(re.search(r"^[ \t]*РАБОЧИЙ[ \t]+ПРОЕКТ[ \t]*$", text, re.I | re.M))
            location = classify(name, text if title else "")
            folder = re.search(r"Том\s*(\d+)", name, re.I)
            volume = re.search(r"\bТом\s+(\d+)\b", text, re.I) if title else None
            code = re.search(r"[А-ЯA-Z0-9/]+/[А-ЯA-Z0-9/\-]+-\d+-(?:КЖ|КМ|АПС)\b", text) if title else None
            if title and code and code[0].split("-")[-1] != section:
                notices.append(f"Шифр {code[0]} на титуле расходится с маркой раздела {section}")
            if folder and volume and folder[1] != volume[1]:
                notices.append(f"На титуле том {volume[1]}, в папке том {folder[1]}")
            if not title:
                notices.append("Титул на первой странице не распознан; здание проверяется по имени файла и штампу")
            if title and not code:
                notices.append("Шифр титула требует ручной проверки")
            cover = root / f"first{i}-1.pdf"
            command("pdfseparate", "-f", "1", "-l", "1", path, root / f"first{i}-%d.pdf")
            covers.append(cover)
            prefix = root / f"image{i}"
            command("pdftoppm", "-scale-to", "1200", "-gray", path, prefix, timeout=90)
            images = sorted(root.glob(f"image{i}-*.pgm"))
            if len(images) != count:
                raise ValueError("Количество изображений отличается от числа страниц")
            for image in images:
                page = int(image.stem.split("-")[-1])
                fingerprints[hashlib.sha256(image.read_bytes()).digest()].append((name, page))
                image.unlink()
            groups[(section, location)].append((name, i, digest, notices))
            copies[digest].append(name)
            rows.append([section, location, name, folder[1] if folder else "", volume[1] if volume else "",
                         code[0] if code else "", "Титул" if title else "Первый лист; сверить вручную",
                         count, i, digest, "; ".join(notices)])
    if not covers:
        raise ValueError("В архиве отсутствуют исходные PDF разделов КМ и АПС")
    command("pdfunite", *covers, root / PAGES)
    questions = ["ГИП проекта. Просьба подтвердить состав выдачи КМ и АПС по зданиям.",
                 "Нумерация приложений соответствует страницам файла «Первые листы.pdf».", ""]
    for (section, location), items in sorted(groups.items()):
        if len(items) == 1 and not items[0][3]:
            continue
        questions.append(f"{section} · {location}.")
        for name, i, _, notices in items:
            questions.append(f"  Приложение, стр. {i}: {name}. " + ". ".join(notices))
        if len({item[2] for item in items}) > 1:
            questions.append("  Получены разные файлы. Какой файл или сочетание листов включить в выдачу?")
        if section == "АПС":
            questions.append("  Где зафиксирован согласованный алгоритм взаимодействия АПС со смежными системами?")
        questions.append("  Просим подтвердить шифр, номер тома и утверждённую редакцию по ведомости выдачи.\n")
    questions.extend(issues)
    page_rows = [["PDF", "PDF стр.", "Другой PDF", "PDF стр.", "Сравнение"]]
    for matches in fingerprints.values():
        for idx, (name, page) in enumerate(matches):
            for other, num in matches[idx+1:]:
                if name != other:
                    page_rows.append([name, page, other, num, "Одинаковое изображение, 1200 px, серый"])
    duplicate_sets = [names for names in copies.values() if len(names) > 1]
    for names in duplicate_sets:
        questions.append("Побайтово совпадающие PDF: " + " / ".join(names))
    summary = (f"Исходных PDF в реестре КМ и АПС: {len(manifest)}. Проверено PDF: {len(covers)}. "
               f"Отсутствует: {len(missing)}. Групп точных копий: {len(duplicate_sets)}. "
               f"Пар совпадающих изображений страниц: {len(page_rows)-1}.")
    questions.extend(["", summary, "Совпадение изображения в контрольном разрешении требует проверки оригиналов. "
                      "Редакцию для выпуска подтверждает ГИП."])
    output = io.BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as result:
        result.writestr(TABLE, csv_bytes(rows))
        result.writestr(QUESTIONS, "\n".join(questions).encode("utf-8-sig"))
        result.writestr(SHEETS, csv_bytes(page_rows))
        result.write(root / PAGES, PAGES)
    return "revision-audit.zip", output.getvalue(), summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Подготовить ZIP разделов КМ и АПС для загрузки в CRM")
    parser.add_argument("project", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    pack(args.project, args.output)
