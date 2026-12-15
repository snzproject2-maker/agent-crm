"""Сборка контекста для LLM (без векторного поиска — INDEX + список книг)."""
from __future__ import annotations

from pathlib import Path

SYSTEM_LEARNING = """Ты — ИИ-ассистент режима «Обучение» системы «Второй мозг»
(обучение архитектора-конструктора работе в ЛИРА-САПФИР).

Правила:
- Отвечай по-русски, кратко и по делу.
- Для просмотра базы знаний используй инструмент list_knowledge.
- Когда пользователь просит загрузить книгу/материал — сформируй разметку
  глав через propose_ingestion (ничего не записывается до подтверждения
  пользователем в интерфейсе).
- Если данных не хватает — задай уточняющий вопрос через ask_clarification.
- Не придумывай содержимое книги — разметка глав описывает только структуру.
"""


def knowledge_summary(knowledge_root: str | Path, max_chars: int = 1500) -> str:
    """Краткая сводка: INDEX.md + список книг в knowledge/books."""
    root = Path(knowledge_root)
    parts: list[str] = []
    index = root / "INDEX.md"
    if index.exists():
        parts.append("INDEX.md:\n" + index.read_text(encoding="utf-8")[:max_chars])
    books = root / "books"
    if books.exists():
        names = sorted(p.name for p in books.iterdir() if p.is_dir())
        if names:
            parts.append("Загруженные книги: " + ", ".join(names))
    return "\n\n".join(parts)


def build_learning_messages(
    user_content: str,
    history: list[dict],
    knowledge_root: str | Path,
) -> list[dict]:
    """messages для LLM: system + последние сообщения + текущее сообщение."""
    msgs: list[dict] = [{"role": "system",
                         "content": SYSTEM_LEARNING + "\n\nКонтекст базы:\n"
                                    + knowledge_summary(knowledge_root)}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    for m in tail:
        role = m["role"]
        content = m.get("content") or ""
        if role == "assistant" and content:
            msgs.append({"role": "assistant", "content": content})
        elif role == "user" and content:
            msgs.append({"role": "user", "content": content})
    if not msgs or msgs[-1].get("content") != user_content:
        msgs.append({"role": "user", "content": user_content})
    return msgs
