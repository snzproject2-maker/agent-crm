"""Сборка контекста для LLM: промпт + INDEX + релевантные фрагменты (поиск, этап 3.5).

Релевантные фрагменты knowledge/ подбираются гибридным поиском
(``tools.search_knowledge``: FTS + вектор, RRF). Если поиск ничего не нашёл
(или индекса ещё нет) — остаётся только INDEX.md из ``knowledge_summary``.
"""
from __future__ import annotations

from pathlib import Path

# --- вложения чата: бюджеты текста для контекста LLM --------------------------------
ATTACH_TEXT_BUDGET_CURRENT = 32000   # символов на текущее сообщение (все файлы суммарно)
ATTACH_TEXT_BUDGET_HISTORY = 12000   # символов на вложения в истории диалога
ATTACH_HISTORY_LOOKBACK = 3          # сколько последних сообщений с файлами помнить
MAX_VISION_IMAGES = 4                # максимум изображений к одному сообщению
MAX_VISION_IMAGE_BYTES = 8 * 1024 * 1024  # максимум размера одного изображения

ATTACHMENT_RULES = (
    "- Если к сообщению пользователя приложены файлы, их извлечённый текст уже включён "
    "в сообщение (изображения могут быть переданы отдельно как vision-вложение). "
    "Анализируй содержимое файлов и ссылайся на имя файла и конкретные фрагменты. "
    "Если текст помечен как обрезанный — честно скажи об этом.\n"
)

HONESTY_RULES = (
    "- НИКОГДА не выдумывай и не утверждай, что действие выполнено, если инструмент "
    "не вернул успешный результат (ok=true, запись файла, коммит). Не придумывай пути "
    "файлов, номера коммитов, содержимое файлов и результаты поиска.\n"
    "- Если действие невозможно или недоступно (нет нужного инструмента, не хватает прав, "
    "нужно подтверждение пользователя, файл защищён от перезаписи) — честно скажи, что "
    "не можешь это сделать, и объясни причину: чего именно не хватает и что должен "
    "сделать пользователь, владелец или архитектор. Лучше честно отказаться и объяснить, "
    "чем соврать или сделать вид, что выполнил.\n"
    "- Удаление файлов и блоков знаний через инструменты недоступно: не имитируй удаление "
    "и не обещай его выполнить. Сообщи, что удаление или замену содержимого может "
    "выполнить только владелец/архитектор вручную или после явного подтверждения.\n"
    "- Если пользователь просит удалить файл/блок/правило — объясни, почему ты этого "
    "не можешь (нет инструмента удаления / нет прав / требуется подтверждение) и "
    "предложи безопасный путь: передать запрос владельцу или архитектору.\n"
)


def model_supports_vision(provider: str | None, model: str | None) -> bool:
    """Поддерживает ли выбранная модель изображения (vision) у провайдера."""
    m = (model or "").lower()
    p = (provider or "").lower()
    if m.startswith(("gpt-4o", "gpt-4.1", "chatgpt-4o")):
        return p in ("", "openai", "openai_compatible")
    if p == "openai":
        return False
    if p == "anthropic" or (not p and m.startswith("claude")):
        return m.startswith(("claude-3", "claude-sonnet-4", "claude-opus-4"))
    return False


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
""" + ATTACHMENT_RULES + HONESTY_RULES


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


def _attachment_raw_text(a: dict) -> str:
    return str(a.get("text_content") or a.get("text_preview") or "").strip()


def _alloc_budget(texts: list[str], total_budget: int) -> list[str]:
    """Жадное распределение бюджета символов между текстами вложений."""
    if not texts:
        return []
    remaining = max(0, int(total_budget))
    out: list[str] = []
    for i, t in enumerate(texts):
        left = len(texts) - i
        share = remaining // left if remaining > 0 else 0
        take = t[:max(0, min(len(t), share))]
        out.append(take)
        remaining -= len(take)
    return out


def _attachments_block(attachments: list[dict], *, budget: int,
                       vision_available: bool = False,
                       vision_included_ids: set[int] | None = None,
                       header: str = "📎 Вложения пользователя:") -> tuple[str, int]:
    """Текстовый блок вложений и число использованных символов текста файлов."""
    vis_ids = vision_included_ids or set()
    raws = [_attachment_raw_text(a) for a in attachments]
    parts = _alloc_budget(raws, budget)
    lines: list[str] = [header] if header else []
    used = 0
    for a, raw, part in zip(attachments, raws, parts):
        name = str(a.get("filename") or "файл")
        kind = str(a.get("kind") or "file")
        try:
            size = int(a.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        note = str(a.get("note") or "").strip()
        head = f"- {name} ({kind}, {size} байт"
        if raw:
            head += f", извлечено {len(raw)} симв."
        lines.append(head + "):")
        if note:
            lines.append(f"  заметка: {note}")
        if raw and part:
            lines.append("--- текст файла ---")
            lines.append(part)
            used += len(part)
            if len(part) < len(raw):
                lines.append(
                    f"[… текст обрезан: показано {len(part)} из {len(raw)} символов; "
                    f"файл целиком не помещается в контекст …]")
            lines.append("--- конец текста файла ---")
        elif kind == "image":
            try:
                aid = int(a.get("id") or 0)
            except (TypeError, ValueError):
                aid = 0
            if aid and aid in vis_ids:
                lines.append("  [изображение передано модели отдельно (vision) — проанализируй его]")
            elif vision_available:
                lines.append("  [изображение не передано (слишком большое или лимит); доступно имя файла]")
            else:
                lines.append("  [изображение: OCR/vision недоступны для текущей модели; "
                             "доступно имя файла]")
        elif kind == "cad":
            lines.append("  [чертёж AutoCAD: текстовое содержимое не извлечено]")
        else:
            lines.append("  [текстовое содержимое не извлечено]")
    return "\n".join(lines), used


def format_user_content(content: str, attachments: list[dict] | None, *,
                        text_budget: int = ATTACH_TEXT_BUDGET_CURRENT,
                        vision_available: bool = False,
                        vision_included_ids: set[int] | None = None) -> str:
    """Дополнить текст сообщения содержимым вложений (для контекста LLM).

    Полный извлечённый текст (text_content) передаётся в пределах text_budget
    символов; при обрезке добавляется явная пометка. Для изображений учитывается,
    переданы ли они модели отдельно как vision-вложение.
    """
    if not attachments:
        return content
    block, _ = _attachments_block(attachments, budget=text_budget,
                                  vision_available=vision_available,
                                  vision_included_ids=vision_included_ids)
    return (content + "\n\n" + block).strip() if content else block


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


def _history_messages(tail: list[dict], *,
                      vision_available: bool = False) -> list[dict]:
    """История диалога; для последних сообщений с файлами — их текст (в бюджете)."""
    idx_with_atts = [i for i, m in enumerate(tail)
                     if m.get("role") == "user" and m.get("attachments")]
    selected = set(idx_with_atts[-ATTACH_HISTORY_LOOKBACK:])
    remaining = ATTACH_TEXT_BUDGET_HISTORY
    rendered: dict[int, str] = {}
    for i in reversed(range(len(tail))):
        m = tail[i]
        if i in selected and remaining > 0:
            block, used = _attachments_block(
                m.get("attachments") or [], budget=remaining,
                vision_available=vision_available, header="")
            base = str(m.get("content") or "")
            rendered[i] = ((base + "\n\n" + block).strip() if base else block.strip())
            remaining = max(0, remaining - used)
        else:
            rendered[i] = _history_content(m)
    out: list[dict] = []
    for i, m in enumerate(tail):
        if rendered.get(i):
            out.append({"role": m["role"], "content": rendered[i]})
    return out


def _user_message(user_content: str, user_images: list[dict] | None) -> dict:
    """Сообщение пользователя: строка или multimodal-массив (text + image_url)."""
    if not user_images:
        return {"role": "user", "content": user_content}
    parts: list[dict] = [{"type": "text", "text": user_content}]
    for img in user_images:
        url = img.get("data_url") if isinstance(img, dict) else str(img)
        if url:
            parts.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": parts}


def _project_rules() -> str:
    return "\n\n" + Path(__file__).with_name("project_rules.md").read_text(encoding="utf-8")


def build_learning_messages(
    user_content: str,
    history: list[dict],
    knowledge_root: str | Path,
    *,
    index_db_path: str | Path | None = None,
    user_images: list[dict] | None = None,
    knowledge_query: str | None = None,
    vision_available: bool = False,
) -> list[dict]:
    """messages для LLM: system + последние сообщения + текущее сообщение."""
    system = (SYSTEM_LEARNING + _project_rules() + "\n\nКонтекст базы:\n"
              + knowledge_summary(knowledge_root))
    frags = knowledge_fragments((user_content if knowledge_query is None else knowledge_query)[:2000], knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    msgs: list[dict] = [{"role": "system", "content": system}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    msgs.extend(_history_messages(tail, vision_available=vision_available))
    last_content = msgs[-1].get("content") if msgs else None
    if not msgs or not isinstance(last_content, str) or last_content != user_content:
        msgs.append(_user_message(user_content, user_images))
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
""" + ATTACHMENT_RULES + HONESTY_RULES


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
    user_images: list[dict] | None = None,
    knowledge_query: str | None = None,
    vision_available: bool = False,
) -> list[dict]:
    """messages для профиля work: system (границы + база + релевантные фрагменты +
    контекст задач) + история + текущее сообщение."""
    system = SYSTEM_WORK + _project_rules() + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    frags = knowledge_fragments((user_content if knowledge_query is None else knowledge_query)[:2000], knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    if tasks is not None:
        system += "\n\nТекущие задачи CRM:\n" + tasks_compact(tasks)
    msgs: list[dict] = [{"role": "system", "content": system}]
    tail = [m for m in history if m.get("role") in ("user", "assistant")][-10:]
    msgs.extend(_history_messages(tail, vision_available=vision_available))
    last_content = msgs[-1].get("content") if msgs else None
    if not msgs or not isinstance(last_content, str) or last_content != user_content:
        msgs.append(_user_message(user_content, user_images))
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
""" + HONESTY_RULES


def build_execution_messages(task: dict, knowledge_root: str | Path, *,
                             index_db_path: str | Path | None = None) -> list[dict]:
    """Контекст для исполнения одной задачи CRM: инструкция исполнителя,
    база знаний (INDEX + релевантные фрагменты по поиску), описание задачи."""
    title = str(task.get("title") or "")
    desc = str(task.get("description") or "")
    query = f"{title} {desc}"
    system = SYSTEM_EXECUTION + _project_rules() + "\n\nКонтекст базы знаний:\n" + knowledge_summary(knowledge_root)
    frags = knowledge_fragments(query, knowledge_root, k=4,
                                index_db_path=index_db_path)
    if frags:
        system += "\n\nРелевантные фрагменты knowledge/:\n" + frags
    user = (f"Выполни задачу #{task.get('id')}: {title}\n\n"
            f"Описание:\n{desc or '(пусто)'}\n\n"
            f"Модуль: {task.get('module') or '—'}, урок: {task.get('lesson_num') or '—'}.\n"
            f"После выполнения переведи задачу в review через request_review.")
    if task.get("review_spec"):
        user += ("\nУсловия сверки от постановщика. Строка из трёх полей задаёт решение, "
                 "из пяти — показатель, А, Б, источник А, источник Б. "
                 "В request_review передай review_report: в каждой строке название | "
                 "принятое значение или разность Б минус А | источник(и) из строки через |. "
                 "Сохрани названия, единицы и ссылки. При отказе исправь ведомость.\n" + task["review_spec"])
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]
