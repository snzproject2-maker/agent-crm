"""Морфология для FTS-поиска: Snowball-стеммер (pystemmer) + токенизация.

Текст и запросы стеммируются ДО индексации/поиска: FTS5 (tokenizer unicode61)
индексирует уже стеммированные столбцы. Коды и номера (СП 20.13330, ГОСТ 27751,
2.01.07-85, 63.13330.2018) не изменяются; русские и английские слова
стеммируются соответствующим Snowball-стеммером. Стоп-слова отбрасываются
до стемминга.

Пример:
    >>> stem_text("Арматуры для плиты перекрытия")
    'арматур плит перекр'
    >>> stem_query("СП 20.13330")
    'сп 20.13330'
"""
from __future__ import annotations

import re

try:
    import Stemmer
except ImportError as exc:  # понятная ошибка, если pystemmer не установлен
    raise ImportError(
        "Не установлен пакет pystemmer (Snowball-стеммер). "
        "Установка: `pip install pystemmer` (например: `uv pip install pystemmer`)."
    ) from exc

# Минимальный список русских стоп-слов (отбрасываются до стемминга).
STOP_WORDS_RU: frozenset[str] = frozenset({
    "и", "в", "во", "на", "с", "со", "по", "для", "что", "это", "как", "а", "но", "не",
    "к", "ко", "от", "до", "из", "у", "за", "о", "об", "при", "без", "над", "под",
    "про", "через", "или", "либо", "же", "бы", "ли", "то", "та", "те", "тот", "этот",
    "эта", "эти", "его", "ее", "их", "также", "если", "там", "тут", "вот",
})

# Токен: буквы/цифры, допускаются внутренние точки и дефисы
# (коды вроде 20.13330, 2.01.07-85, слова через дефис: ЛИРА-САПР).
_TOKEN_RE = re.compile(r"[0-9A-Za-zА-Яа-яЁё]+(?:[.\-][0-9A-Za-zА-Яа-яЁё]+)*")

_STEMMER_RU = Stemmer.Stemmer("russian")
_STEMMER_EN = Stemmer.Stemmer("english")


def _process_token(raw: str) -> list[str]:
    """Обработать один сырой токен: регистр, стоп-слова, коды, стемминг."""
    tok = raw.lower().replace("ё", "е")
    if not tok:
        return []
    # Цифры, коды и номера не стеммируются — сохраняются как есть.
    if any(ch.isdigit() for ch in tok):
        return [tok]
    if "-" in tok:
        # слово через дефис (ЛИРА-САПР) — обрабатываем части независимо
        out: list[str] = []
        for part in tok.split("-"):
            out.extend(_process_token(part))
        return out
    if tok in STOP_WORDS_RU:
        return []
    if re.search(r"[а-я]", tok):
        return [_STEMMER_RU.stemWord(tok)]
    if re.search(r"[a-z]", tok):
        return [_STEMMER_EN.stemWord(tok)]
    return [tok]


def stem_text(text: str) -> str:
    """Стеммировать текст: вернуть стеммированные токены через пробел.

    Цифры и коды (СП, ГОСТ, 20.13330, 2.01.07-85) сохраняются как есть
    (в нижнем регистре); стоп-слова отбрасываются до стемминга.
    """
    if not text:
        return ""
    out: list[str] = []
    for raw in _TOKEN_RE.findall(text):
        out.extend(_process_token(raw))
    return " ".join(out)


def stem_query(query: str) -> str:
    """Стемминг поискового запроса (та же логика, что и для текста)."""
    return stem_text(query or "")
