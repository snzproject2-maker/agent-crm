"""Сопоставить формулировки замечаний и текстовые признаки на заданных листах."""
import io
import json
import re
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from revision_audit import command, csv_bytes


def normalized(text):
    text = text.casefold().replace("ё", "е").replace("−", "-")
    text = re.sub(r"(?<=\d),(?=\d)", ".", text)
    return " ".join(text.split())


def contains(text, term):
    term = normalized(term)
    return bool(term and re.search(r"(?<!\w)" + re.escape(term) + r"(?!\w)", text))


def audit(root, source):
    table = [["Замечание", "Формулировка", "Исходный документ", "Источник проверки", "Найдено",
              "Не найдено", "Статус текстовой сверки", "Для решения ответственного"]]
    excerpts, page_files, documents = {}, [], {}
    with ZipFile(source) as archive:
        infos = archive.infolist()
        if len(infos) > 80 or len(set(archive.namelist())) != len(infos) or sum(f.file_size for f in infos) > 80*1024**2:
            raise ValueError("Превышен предел комплекта или повторены имена")
        plan = json.loads(archive.read("Проверка.json"))
        document = plan["замечания"]
        if Path(document).suffix.lower() != ".doc":
            raise ValueError("Требуется исходный DOC замечаний")
        doc = root / "remarks.doc"
        doc.write_bytes(archive.read(document))
        original = normalized(command("catdoc", doc).decode(errors="replace"))
        items = plan["позиции"]
        if not 0 < len(items) <= 100:
            raise ValueError("В карте допускается от 1 до 100 позиций")
        for item in items:
            quote = item["формулировка"]
            if not contains(original, quote):
                raise ValueError("Формулировка не найдена в DOC: " + quote)
            refs = item["листы"]
            if not refs:
                table.append([item["тема"], quote, document, "", "", "", "Требуется документ", item["запрос"]])
            for ref in refs:
                name, page, terms = ref
                if not isinstance(page, int) or page < 1 or not terms or not all(isinstance(t,str) and t.strip() for t in terms):
                    raise ValueError("Проверьте номер страницы и текстовые признаки")
                if Path(name).suffix.lower() != ".pdf":
                    raise ValueError("Лист должен ссылаться на PDF")
                if name not in documents:
                    path = root / f"source-{len(documents)}.pdf"
                    path.write_bytes(archive.read(name))
                    documents[name] = path
                key = (name, page)
                if key not in excerpts:
                    if len(page_files) >= 150:
                        raise ValueError("Превышен предел приложения в 150 страниц")
                    path = documents[name]
                    text = command("pdftotext", "-f", str(page), "-l", str(page), "-layout", path, "-")
                    number = len(page_files)+1
                    prefix = f"evidence-{number}-"
                    command("pdfseparate", "-f", str(page), "-l", str(page), path, root/(prefix+"%d.pdf"))
                    page_files.append(root/(prefix+str(page)+".pdf"))
                    excerpts[key] = normalized(text.decode(errors="replace")), number
                text, number = excerpts[key]
                found = [t for t in terms if contains(text,t)]
                missing = [t for t in terms if t not in found]
                table.append([item["тема"], quote, document, f"{name}, PDF стр. {page}; приложение стр. {number}",
                              "; ".join(found), "; ".join(missing),
                              "Нужна сверка листа" if missing else "Признаки найдены", item["запрос"]])
    if not page_files:
        raise ValueError("Нужна хотя бы одна проверяемая страница PDF")
    command("pdfunite", *page_files, root/"Листы.pdf")
    questions = "\n\n".join(i["тема"]+"\n"+i["запрос"] for i in items)
    output = io.BytesIO()
    with ZipFile(output,"w",compression=ZIP_DEFLATED) as z:
        z.writestr("Контроль замечаний.csv", csv_bytes(table))
        z.writestr("Вопросы конструктору.txt", questions.encode("utf-8-sig"))
        z.write(root/"Листы.pdf","Листы.pdf")
    return "remarks-check.zip", output.getvalue(), (f"Позиций: {len(items)}. Приложено страниц: {len(page_files)}. "
        f"Строк для ручной сверки или запроса документа: {sum(r[6]!='Признаки найдены' for r in table[1:])}. "
        "Подтверждение закрытия требуется от ответственного.")
