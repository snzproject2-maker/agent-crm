"""Сборка контекста для LLM: промпт + INDEX + релевантные фрагменты (поиск, этап 3.5).

Релевантные фрагменты knowledge/ подбираются гибридным поиском
(``tools.search_knowledge``: FTS + вектор, RRF). Если поиск ничего не нашёл
(или индекса ещё нет) — остаётся только INDEX.md из ``knowledge_summary``.
"""
from __future__ import annotations

from pathlib import Path

SYSTEM_LEARNING = """Ты — ИИ-ассистент режима «Обучение» системы «Второй мозг»
(обучение архитектора-конструктора работе в ЛИРА-САПФИР).

Правила:
- Отвечай по-русски, кратко и по делу.
- Для поиска по базе знаний используй search_knowledge (гибридный поиск: точные
  термины + смысл); прочитать файл целиком — read_knowledge; список файлов — list_knowledge.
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


def knowledge_fragments(query: str, knowledge_root: str | Path, *,
                        k: int = 4, index_db_path: str | Path | None = None) -> str:
    """Блок релевантных фрагментов knowledge/ через search_knowledge (этап 3.5).

    Возвращает текст с чанками (path / chapter / score / content) или пустую
    строку, если поиск ничего не нашёл (тогда остаётся fallback — INDEX.md).
    """
    query = (query or "").strip()
    if not query:
        return ""
    try:
        import tools
        hits = tools.search_knowledge(query, k, index_db_path=index_db_path)
    except Exception as exc:  # noqa: BLE001 — поиск не должен ломать сборку контекста
        print(f"[context] search_knowledge недоступен: {exc}")
        hits = []
    if not hits:
        return ""
    parts: list[str] = []
    for h in hits:
        title = str(h.get("path") or "")
        chapter = str(h.get("chapter") or "")
        if chapter:
            title += f" [{chapter}]"
        score = float(h.get("score") or 0.0)
        parts.append(f"--- {title} (score {score:.3f}) ---\n{h.get('content', '')}")
    return "\n\n".join(parts)


def format_user_content(content: str, attachments: list[dict] | None) -> str:
    """Дополнить текст сообщения описанием вложений (для контекста LLM)."""
    if not attachments:
        return content
    lines: list[str] = []
    if content:
        lines.append(content)
    lines.append("")
    lines.append("📎 Вложения пользователя:")
    for a in attachments:
        name = str(a.get("filename") or "файл")
        kind = str(a.get("kind") or "file")
        try:
            size = int(a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        lines.append(f"- {name} ({kind}, {size} байт)")
        preview = str(a.get("text_preview") or "").strip()
        if preview:
            lines.append("--- начало текста файла ---")
            lines.append(preview[:6000])
            lines.append("--- конец текста файла ---")
        elif kind == "image":
            lines.append("  [изображение: OCR не выполняется, доступно имя файла]")
        elif kind == "cad":
            lines.append("  [чертёж AutoCAD: бинарный файл, текст не извлечён]")
        else:
            lines.append("  [текстовое содержимое не извлечено]")
    return "\n".join(lines).strip()


def _history_content(m: dict) -> str:
    """Текст сообщения истории + пометка о вложениях (если были)."""
    content = str(m.get("content") or "")
    atts = m.get("attachments") or []
    if atts:
        names = ", ".join(str(a.get("filename") or "?") for a in atts)
        suffix = f"[вложения: {names}]"
        if suffix not in content:
            content = (content + " " + suffix).strip()
    return content


def build_learning_messages(
    user_content: str,
    history: list[dict],
    knowledge_root: str | Path,
    *,
    index_db_path: str | Path | None = None,
) -> list[dict]:
    """messages для LLM: system + последние сообщения + текущее сообщение."""
    system = (SYSTEM_LEARNING + "\n\nКонтекст базы:\n"
              + knowledge_summary(knowledge_root))
    frags = knowledge_fragments(user_content, knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    msgs: list[dict] = [{"role": "system", "content": system}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    for m in tail:
        role = m["role"]
        content = _history_content(m)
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
- Для справок по базе знаний используй search_knowledge (гибридный поиск: точные
  термины + смысл) и read_knowledge (файл целиком); список файлов — list_knowledge.
- Знания из диалога оформляй через propose_knowledge (файлы типов rule/principle/tool);
  запись произойдёт только после подтверждения пользователем.
- Задачи обновляй через update_task (статусы in_progress/review) и request_review;
  не трогай завершённые (done) задачи.
- Если данных не хватает — задай уточняющий вопрос через ask_clarification.
"""


def relevant_knowledge_files(knowledge_root: str | Path, query: str,
                             limit: int = 3, max_chars: int = 1200) -> list[tuple[str, str]]:
    """До `limit` файлов из knowledge/, релевантных запросу (простое совпадение слов).

    Устаревшая эвристика (до этапа 3.5); оставлена как публичная функция.
    В сборке контекста теперь используется :func:`knowledge_fragments`.
    """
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
    *,
    index_db_path: str | Path | None = None,
) -> list[dict]:
    """messages для профиля work: system (границы + база + релевантные фрагменты +
    контекст задач) + история + текущее сообщение."""
    system = SYSTEM_WORK + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    frags = knowledge_fragments(user_content, knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    if tasks is not None:
        system += "\n\nТекущие задачи CRM:\n" + tasks_compact(tasks)
    msgs: list[dict] = [{"role": "system", "content": system}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    for m in tail:
        role, content = m["role"], _history_content(m)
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
- Для справок используй search_knowledge (гибридный поиск по базе знаний: точные
  термины + смысл) и read_knowledge (файл целиком); список файлов — list_knowledge.
- Когда задача выполнена — переведи её в статус review через request_review
  (с причиной/итогом). Промежуточные статусы — update_task (in_progress/review).
- Завершённые задачи (done) не трогай.
"""


def build_execution_messages(task: dict, knowledge_root: str | Path, *,
                             index_db_path: str | Path | None = None) -> list[dict]:
    """Контекст для исполнения одной задачи CRM: инструкция исполнителя,
    база знаний (INDEX + релевантные фрагменты по поиску), описание задачи."""
    title = str(task.get("title") or "")
    desc = str(task.get("description") or "")
    query = f"{title} {desc}"
    system = SYSTEM_EXECUTION + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    frags = knowledge_fragments(query, knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    user = (f"Выполни задачу #{task.get('id')}: {title}\n\n"
            f"Описание:\n{desc or '(пусто)'}\n\n"
            f"Модуль: {task.get('module') or '—'}, урок: {task.get('lesson_num') or '—'}.\n"
            f"После выполнения переведи задачу в review через request_review.")
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
