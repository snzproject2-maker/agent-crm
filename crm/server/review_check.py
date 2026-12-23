"""Проверка ведомости по исходным строкам, зафиксированным постановщиком."""
from decimal import Decimal
import re


def rows(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 20000:
        raise ValueError("Требуется заполненная ведомость до 20 000 знаков.")
    result = {}
    for line in text.strip().splitlines():
        if not line.strip():
            continue
        key, *fields = [part.strip() for part in line.split("|")]
        if not key or key in result or not fields or not all(fields):
            raise ValueError("Пропущено поле или повторена строка: " + key)
        result[key] = fields
    return result


def number(value):
    if not re.fullmatch(r"[+−-]?\d{1,15}([.,]\d{1,8})?", value):
        raise ValueError("Ожидается десятичное число без разделителей тысяч: " + value)
    return Decimal(value.replace(",", ".").replace("−", "-"))


def reference(sheet, decision=False):
    locator = r"(?:решение\s*№|запись\s*№|(?:стр\.|лист)\s*)" if decision else r"(?:стр\.|лист)\s*"
    if not re.search(locator + r"\s*\d+\b", sheet, re.I):
        raise ValueError("Укажите источник с номером страницы, листа или решения: " + sheet)
    if not decision and not re.search(r"\S.+\s+(?:стр\.|лист)\s*\d+", sheet, re.I):
        raise ValueError("Укажите имя документа перед страницей или листом: " + sheet)


def expected(spec):
    checks = {}
    for key, fields in rows(spec).items():
        if len(fields) == 2:
            value, source = fields
            reference(source, decision=True)
            checks[key] = (number(value), [source])
        elif len(fields) == 4:
            first, second, left, right = fields
            reference(left)
            reference(right)
            checks[key] = (number(second) - number(first), [left, right])
        else:
            raise ValueError("Неверное количество полей в исходной строке: " + key)
    return checks


def verify(spec, report):
    checks, actual = expected(spec), rows(report)
    if checks.keys() != actual.keys():
        raise ValueError("Строки результата должны соответствовать заданию. Проверьте: " +
                         ", ".join(sorted(checks.keys() ^ actual.keys())))
    errors = []
    for key, (target, sources) in checks.items():
        value, *cited = actual[key]
        if number(value) != target:
            errors.append(key + " — значение расходится с решением или формулой Б минус А")
        if cited != sources:
            errors.append(key + " — укажите источники из задания в том же порядке")
    if errors:
        raise ValueError("\n".join(errors))
