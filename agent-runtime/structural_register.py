"""Извлечения для ведомости. Числа и материалы берутся только из документа."""
import re

# Заголовки конструктивных решений встречаются и внутри строки многоколоночного PDF.
ELEMENT = re.compile(r'\b(наружные (?:несущие )?стены|внутренние (?:несущие )?стены|'
                     r'несущие стены|фундаменты?|перекрытия|колонны|балки|лестница|кровля|'
                     r'перегородки)\s*:\s*', re.I)
SHEET = re.compile(r'^([\d.\-–]+)\s+([^.:\n]{2,70})\.\s*((?:план|разрез|фасад)[^.!?]{0,80})', re.I)
THICKNESS = re.compile(r'толщин(?:ой|а)\s+(\d+(?:[.,]\d+)?\s*(?:мм|см|м))\b', re.I)


def requested(text):
    return bool(re.search(r'ведомост\w* исходн|конструктивн\w* решени|расч[её]т|армирован|чертеж\w* КЖ',
                          text or '', re.I))


def standalone_request(text):
    return bool(re.search(r'ведомост\w* исходн', text or '', re.I))


def register(documents):
    lines = []
    for doc in documents.values():
        buildings = {}
        evidence = []
        for page, content in enumerate(doc.pages, 1):
            for line in content.splitlines():
                sheet = SHEET.match(line)
                if sheet:
                    title = sheet[2].strip()
                    if title not in buildings:
                        buildings[title] = []
                    buildings[title].append(f'{sheet[1]} (PDF стр. {page})')
                label = ELEMENT.search(line)
                if not label:
                    continue
                # Законченная фраза либо до первой запятой: не захватываем
                # соседнюю колонку или оборванное продолжение без проверки.
                value = re.split(r'[.;](?:\s|$)|,\s*(?:с наружным|с внутренним)', line[label.end():], 1)[0].strip()
                if not value:
                    continue
                thickness = THICKNESS.search(value)
                parameter = 'материал и толщина' if thickness else 'проектное описание'
                evidence.append(f'• {label[1]} — {parameter}: «{value}» (PDF стр. {page}).')
        if not evidence and not buildings:
            continue
        lines.append(f'Ведомость исходных данных — {doc.filename}')
        for title, sheets in buildings.items():
            lines.append(f'{title} — проектные листы по ведомости: {", ".join(dict.fromkeys(sheets))}. '
                         'Проверить привязку конструктивных решений к планам этого объекта.')
        if evidence:
            lines.append('Прямые указания в тексте. При отсутствии явной привязки применимость к каждому зданию требует сверки:')
            lines.extend(dict.fromkeys(evidence))
        lines.append('Для расчёта уточнить по каждому объекту: нагрузки и их сочетания, опирание и пролёты; '
                     'для основания — инженерно-геологический разрез и характеристики грунтов. '
                     'Статус этих сведений проверяется по листам и изысканиям.')
        lines.append('Определить расчётом: размеры и несущую способность элементов, '
                     'для железобетона — требуемое армирование. Схемы армирования и чертежи КЖ — выходные документы.')
    return '\n'.join(lines)
