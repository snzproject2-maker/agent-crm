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


SYSTEM_WORK = """Ты — ИИ-ассистент режима «Работа» системы «Второй мозг»
 (роль: архитектор-методист, помогаешь владельцу/архитектору вести обучение).

Правила и границы:
- Отвечай по-русски, кратко и по делу.
- НЕ меняй настройки системы и НЕ трогай пользователей (users).
- НЕ выходи за пределы каталога knowledge/.
- Знания из диалога оформляй через propose_knowledge (файлы типов rule/principle/tool);
  запись произойдёт только после подтверждения пользователем.
- Задачи обновляй через update_task (статусы in_progress/review) и request_review;
  не трогай завершённые (done) задачи.
- Если данных не хватает — задай уточняющий вопрос через ask_clarification.
"""


def relevant_knowledge_files(knowledge_root: str | Path, query: str,
                             limit: int = 3, max_chars: int = 1200) -> list[tuple[str, str]]:
    """До `limit` файлов из knowledge/, релевантных запросу (без векторного поиска,
    простое совпадение слов)."""
    root = Path(knowledge_root)
    words = [w.lower() for w in __import__("re").findall(r"[\wа-яё]{4,}", query or "")]
    if not words:
        return []
    scored: list[tuple[int, Path]] = []
    for p in root.rglob("*.md"):
        if p.name == "INDEX.md":
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            continue
        score = sum(text.count(w) for w in words)
        if score:
            scored.append((score, p))
    scored.sort(key=lambda x: (-x[0], str(x[1])))
    out: list[tuple[str, str]] = []
    for _, p in scored[:limit]:
        try:
            body = p.read_text(encoding="utf-8", errors="ignore")[:max_chars]
        except OSError:
            continue
        out.append((p.relative_to(root).as_posix(), body))
    return out


def tasks_compact(tasks: list[dict], limit: int = 10) -> str:
    """Компактная сводка задач для контекста (id, статус, название, исполнитель)."""
    if not tasks:
        return "Задач нет."
    lines = []
    for t in tasks[:limit]:
        assignee = t.get("assignee_name") or t.get("assignee_id") or "—"
        lines.append(f"#{t['id']} [{t.get('status', '')}] {t.get('title', '')} "
                     f"(исп.: {assignee})")
    return "\n".join(lines)


def build_work_messages(
    user_content: str,
    history: list[dict],
    knowledge_root: str | Path,
    tasks: list[dict] | None = None,
) -> list[dict]:
    """messages для профиля work: system (границы + база + релевантные файлы +
    контекст задач) + история + текущее сообщение."""
    system = SYSTEM_WORK + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    rel = relevant_knowledge_files(knowledge_root, user_content)
    if rel:
        system += "\n\nРелевантные файлы knowledge/:\n" + "\n\n".join(
            f"--- {path} ---\n{text}" for path, text in rel)
    if tasks is not None:
        system += "\n\nТекущие задачи CRM:\n" + tasks_compact(tasks)
    msgs: list[dict] = [{"role": "system", "content": system}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    for m in tail:
        role, content = m["role"], m.get("content") or ""
        if content:
            msgs.append({"role": role, "content": content})
    if not msgs or msgs[-1].get("content") != user_content:
        msgs.append({"role": "user", "content": user_content})
    return msgs


SYSTEM_EXECUTION = """Ты — ИИ-исполнитель задач системы «Второй мозг».
Ты получаешь задачу из CRM (назначена обучающемуся/проекту) и выполняешь её.

Правила и границы:
- Отвечай по-русски, по делу, кратко.
- НЕ меняй настройки системы и НЕ трогай пользователей (users).
- НЕ выходи за пределы каталога knowledge/.
- Для справок используй list_knowledge.
- Когда задача выполнена — переведи её в статус review через request_review
  (с причиной/итогом). Промежуточные статусы — update_task (in_progress/review).
- Завершённые задачи (done) не трогай.
"""


def build_execution_messages(task: dict, knowledge_root: str | Path) -> list[dict]:
    """Контекст для исполнения одной задачи CRM: инструкция исполнителя,
    база знаний (INDEX + до 3 релевантных файлов), описание задачи."""
    title = str(task.get("title") or "")
    desc = str(task.get("description") or "")
    query = f"{title} {desc}"
    system = SYSTEM_EXECUTION + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    rel = relevant_knowledge_files(knowledge_root, query)
    if rel:
        system += "\n\nРелевантные файлы knowledge/:\n" + "\n\n".join(
            f"--- {path} ---\n{text}" for path, text in rel)
    user = (f"Выполни задачу #{task.get('id')}: {title}\n\n"
            f"Описание:\n{desc or '(пусто)'}\n\n"
            f"Модуль: {task.get('module') or '—'}, урок: {task.get('lesson_num') or '—'}.\n"
            f"После выполнения переведи задачу в review через request_review.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
