"""Инструменты рантайма: профиль learning (ingestion). Этап 2.1."""
from __future__ import annotations

import json
import re
import subprocess
from datetime import date
from pathlib import Path

# --- этап 3.5: инструменты векторного поиска по базе знаний -------------------------
SEARCH_KNOWLEDGE_TOOL = {
    "type": "function",
    "function": {
        "name": "search_knowledge",
        "description": "Гибридный поиск по базе знаний knowledge/ (точные термины + смысл, "
                       "RRF). Возвращает релевантные фрагменты с метаданными "
                       "(path, chapter, content, score). Используй для справок.",
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "поисковый запрос"},
                "k": {"type": "integer", "description": "сколько фрагментов вернуть (по умолчанию 5)"},
            },
            "required": ["query"],
        },
    },
}

READ_KNOWLEDGE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_knowledge",
        "description": "Прочитать файл knowledge/ целиком (только .md внутри knowledge/, "
                       "путь относительный, без выхода за пределы каталога).",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string",
                         "description": "путь относительно knowledge/, например rules/seysmicheskiy-shov.md"},
            },
            "required": ["path"],
        },
    },
}

LEARNING_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_knowledge",
            "description": "Посмотреть, какие знания уже есть в knowledge/ (файлы, книги).",
            "parameters": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "description": "фильтр по type из frontmatter"},
                    "query": {"type": "string", "description": "подстрока поиска"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "propose_ingestion",
            "description": "Сформировать черновик разметки книги (главы). Ничего не пишет — "
                           "черновик показывается пользователю справа для подтверждения.",
            "parameters": {
                "type": "object",
                "properties": {
                    "book_slug": {"type": "string", "description": "латинский slug книги, [a-z0-9-]"},
                    "chapters": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "start": {"type": "integer"},
                                "end": {"type": "integer"},
                            },
                            "required": ["title", "start", "end"],
                        },
                    },
                },
                "required": ["book_slug", "chapters"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize_ingestion",
            "description": "Записать книгу после подтверждения: файлы в knowledge/books/<slug>/, "
                           "обновить INDEX.md, git-коммит [agent]. Вызывается только после "
                           "подтверждения пользователем в интерфейсе.",
            "parameters": {
                "type": "object",
                "properties": {"confirm": {"type": "boolean"}},
                "required": ["confirm"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_clarification",
            "description": "Задать уточняющий вопрос пользователю, если данных не хватает.",
            "parameters": {
                "type": "object",
                "properties": {"question": {"type": "string"}},
                "required": ["question"],
            },
        },
    },
    SEARCH_KNOWLEDGE_TOOL,
    READ_KNOWLEDGE_TOOL,
]


def slugify(text: str) -> str:
    tr = str.maketrans("абвгдеёжзийклмнопрстуфхцчшщъыьэюя",
                       "abvgdeejzijklmnoprstufhccss_yyuea")
    s = (text or "").lower().translate(tr)
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "chapter"


def parse_frontmatter(text: str) -> dict:
    if not text.startswith("---"):
        return {}
    end = text.find("\n---", 3)
    if end == -1:
        return {}
    meta: dict = {}
    for line in text[3:end].splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            meta[k.strip()] = v.strip()
    return meta


def list_knowledge(knowledge_root: str | Path, type: str | None = None,
                   query: str | None = None) -> list[dict]:
    root = Path(knowledge_root)
    items: list[dict] = []
    for p in sorted(root.rglob("*.md")):
        rel = p.relative_to(root).as_posix()
        text = p.read_text(encoding="utf-8", errors="ignore")
        meta = parse_frontmatter(text)
        if type and meta.get("type") != type:
            continue
        if query and query.lower() not in text.lower():
            continue
        items.append({"path": rel, "slug": meta.get("slug", rel),
                      "type": meta.get("type", ""), "title": meta.get("title", p.stem)})
    return items


def _chapter_file_text(book_slug: str, idx: int, chapter: dict) -> tuple[str, str]:
    title = str(chapter.get("title") or f"Глава {idx}").strip()
    start, end = chapter.get("start", ""), chapter.get("end", "")
    fname = f"{idx:02d}-{slugify(title)}.md"
    today = date.today().isoformat()
    text = (
        "---\n"
        "type: book-chapter\n"
        f"slug: {book_slug}/{idx:02d}-{slugify(title)}\n"
        f"tags: [ingestion, {book_slug}]\n"
        "source: ingestion\n"
        f"date: {today}\n"
        "status: draft\n"
        f"book: {book_slug}\n"
        f"chapter: {title}\n"
        f"range: {start}-{end}\n"
        "---\n\n"
        f"# {title}\n\n"
        "## Описание\n\n"
        "## Когда применять\n\n"
        "## Входы\n\n"
        "## Выходы\n\n"
        "## Ограничения\n\n"
        "## Примеры\n\n"
        "## Связи\n"
    )
    return fname, text


def propose_ingestion(book_slug: str, chapters: list[dict]) -> dict:
    """Черновик разметки. Ничего не пишет на диск."""
    slug = slugify(book_slug)
    if not chapters:
        raise ValueError("нужен хотя бы один раздел chapters")
    lines = [f"### Книга `{slug}` — {len(chapters)} глав(ы)", ""]
    for i, ch in enumerate(chapters, 1):
        lines.append(f"{i}. **{ch.get('title', '')}** (стр. {ch.get('start', '?')}–{ch.get('end', '?')})")
    lines += ["", "После подтверждения: файлы `knowledge/books/" + slug +
              "/`, обновление INDEX.md и git-коммит `[agent]`."]
    draft_id = f"ingest-{slug}-{date.today().strftime('%Y%m%d')}"
    card = {
        "type": "draft",
        "id": draft_id,
        "title": f"Загрузка книги: {slug}",
        "content": "\n".join(lines),
    }
    payload = {"book_slug": slug, "chapters": chapters}
    return {"card": card, "payload": payload}


def _git_commit(repo_root: Path, rel_paths: list[str], message: str) -> str | None:
    try:
        existing = [p for p in rel_paths if (repo_root / p).exists()]
        if not existing:
            return None
        subprocess.run(["git", "add", *existing], cwd=repo_root, check=True,
                       capture_output=True, text=True, timeout=30)
        r = subprocess.run(
            ["git", "-c", "user.name=ИИ-агент", "-c", "user.email=agent@agent-crm.local",
             "commit", "-m", message],
            cwd=repo_root, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return None
        h = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=repo_root,
                           capture_output=True, text=True, timeout=10)
        return h.stdout.strip() or None
    except Exception:
        return None


def _update_index(knowledge_root: Path) -> None:
    index = knowledge_root / "INDEX.md"
    books_dir = knowledge_root / "books"
    lines = ["<!-- books:start -->", "## Книги (загружено агентом)", ""]
    if books_dir.exists():
        for b in sorted(p for p in books_dir.iterdir() if p.is_dir()):
            files = sorted(f.name for f in b.glob("*.md"))
            lines.append(f"- `{b.name}` — глав: {len(files)}")
            for f in files:
                lines.append(f"  - [{b.name}/{f}](books/{b.name}/{f})")
    lines.append("<!-- books:end -->")
    block = "\n".join(lines)
    text = index.read_text(encoding="utf-8") if index.exists() else "# База знаний\n"
    if "<!-- books:start -->" in text and "<!-- books:end -->" in text:
        pre = text.split("<!-- books:start -->")[0]
        post = text.split("<!-- books:end -->")[1]
        text = pre + block + post
    else:
        text = text.rstrip() + "\n\n" + block + "\n"
    index.write_text(text, encoding="utf-8")


def _chapter_has_real_content(text: str) -> bool:
    """Есть ли в файле главы содержательный текст помимо шаблонных заголовков."""
    body = re.sub(r"^---\s*\n.*?\n---\s*\n?", "", text or "", flags=re.S)
    template_headers = {
        "## Описание", "## Когда применять", "## Входы", "## Выходы",
        "## Ограничения", "## Примеры", "## Связи",
    }
    for line in body.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s in template_headers:
            continue
        return True
    return False


def finalize_ingestion(knowledge_root: str | Path, book_slug: str,
                       chapters: list[dict], confirm: bool = False,
                       edits: str | None = None) -> dict:
    if not confirm:
        return {"ok": False, "error": "требуется подтверждение пользователя"}
    root = Path(knowledge_root)
    slug = slugify(book_slug)
    book_dir = root / "books" / slug
    # Сначала проверяем все целевые файлы: существующий материал затирать нельзя
    planned: list[tuple[str, str]] = []
    protected: list[str] = []
    for i, ch in enumerate(chapters, 1):
        fname, text = _chapter_file_text(slug, i, ch)
        target = book_dir / fname
        if target.exists():
            try:
                old_text = target.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                old_text = ""
            if _chapter_has_real_content(old_text):
                protected.append(f"knowledge/books/{slug}/{fname}")
        planned.append((fname, text))
    if protected:
        return {
            "ok": False,
            "error": (
                "файл(ы) уже содержат материал и защищены от перезаписи: "
                + ", ".join(protected)
                + ". Удаление или замену содержимого может выполнить только "
                  "владелец/архитектор вручную."),
            "protected": protected,
        }
    book_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for fname, text in planned:
        (book_dir / fname).write_text(text, encoding="utf-8")
        written.append(f"knowledge/books/{slug}/{fname}")
    _update_index(root)
    repo_root = root.parent
    commit = _git_commit(
        repo_root,
        ["knowledge/books", "knowledge/INDEX.md"],
        f"[agent] ingestion: {slug} ({len(chapters)} глав)")
    report = (f"✅ Книга `{slug}` записана: файлов {len(written)}, "
              f"INDEX.md обновлён" +
              (f", коммит `{commit}`" if commit else ", коммит не создан") +
              (f". Правка пользователя учтена: «{edits[:120]}»" if edits else "") + ".")
    return {"ok": True, "book_slug": slug, "files": written, "commit": commit,
            "report": report}


def ask_clarification(question: str) -> dict:
    return {"ok": True, "question": question}


# --- профиль WORK (этап 2.2) ------------------------------------------------------
WORK_TOOLS = [
    LEARNING_TOOLS[0],  # list_knowledge
    {
        "type": "function",
        "function": {
            "name": "propose_knowledge",
            "description": "Предложить к записи файлы знаний из диалога (черновик → панель справа). "
                           "Ничего не пишет до подтверждения пользователем.",
            "parameters": {
                "type": "object",
                "properties": {
                    "files": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "type": {"type": "string", "enum": ["rule", "principle", "tool"]},
                                "slug": {"type": "string"},
                                "content": {"type": "string"},
                            },
                            "required": ["type", "slug", "content"],
                        },
                    },
                },
                "required": ["files"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finalize_knowledge",
            "description": "Записать знания после подтверждения: knowledge/rules|principles|tools/<slug>.md "
                           "(source: dialog), INDEX.md, git-коммит [agent]. Только после подтверждения.",
            "parameters": {
                "type": "object",
                "properties": {"confirm": {"type": "boolean"}},
                "required": ["confirm"],
            },
        },
    },
    LEARNING_TOOLS[3],  # ask_clarification
    {
        "type": "function",
        "function": {
            "name": "update_task",
            "description": "Обновить статус задачи CRM (только in_progress / review; done не трогать) "
                           "и при необходимости добавить комментарий.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "status": {"type": "string", "enum": ["in_progress", "review"]},
                    "review_report": {"type": "string", "description": "Ведомость сверки по строкам задания, поля через |"},
                    "comment": {"type": "string"},
                },
                "required": ["task_id", "status"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "request_review",
            "description": "Перевести задачу CRM в статус «На проверке» и добавить комментарий с причиной.",
            "parameters": {
                "type": "object",
                "properties": {
                    "task_id": {"type": "integer"},
                    "reason": {"type": "string"},
                    "review_report": {"type": "string", "description": "Ведомость сверки, по одной строке на показатель"},
                },
                "required": ["task_id", "reason"],
            },
        },
    },
    SEARCH_KNOWLEDGE_TOOL,
    READ_KNOWLEDGE_TOOL,
]

WORK_FOLDERS = {"rule": "rules", "principle": "principles", "tool": "tools"}


def _work_file_text(type_: str, slug: str, content: str) -> tuple[str, str, str]:
    folder = WORK_FOLDERS.get(type_, "rules")
    fname = f"{slugify(slug)}.md"
    body = content.strip()
    if "## " not in body:
        body = ("## Описание\n\n" + body + "\n\n## Когда применять\n\n## Входы\n\n"
                "## Выходы\n\n## Ограничения\n\n## Примеры\n\n## Связи")
    today = date.today().isoformat()
    text = (
        "---\n"
        f"type: {type_}\n"
        f"slug: {slugify(slug)}\n"
        f"tags: [dialog, {type_}]\n"
        "source: dialog\n"
        f"date: {today}\n"
        "status: draft\n"
        "---\n\n"
        f"# {slug}\n\n"
        f"{body}\n"
    )
    return folder, fname, text


def normalize_work_files(files: list[dict]) -> list[dict]:
    norm: list[dict] = []
    for f in files or []:
        t = str(f.get("type") or "rule").strip().lower()
        if t not in WORK_FOLDERS:
            raise ValueError("type должен быть rule|principle|tool")
        slug = slugify(str(f.get("slug") or ""))
        content = str(f.get("content") or "").strip()
        if not content:
            raise ValueError("пустой content")
        norm.append({"type": t, "slug": slug, "content": content[:4000]})
    if not norm:
        raise ValueError("нужен хотя бы один файл")
    return norm


def propose_knowledge(files: list[dict]) -> dict:
    """Черновик файлов знаний (из диалога). Ничего не пишет на диск."""
    norm = normalize_work_files(files)
    lines = [f"### Знания к записи: {len(norm)} файл(а)", ""]
    for i, f in enumerate(norm, 1):
        folder = WORK_FOLDERS[f["type"]]
        preview = f["content"][:200].replace("\n", " ")
        lines.append(f"{i}. **{folder}/{f['slug']}.md** ({f['type']}) — {preview}")
    lines += ["", "После подтверждения: `knowledge/<rules|principles|tools>/`, "
                  "обновление INDEX.md, git-коммит `[agent]`."]
    draft_id = f"know-{date.today().strftime('%Y%m%d')}-{norm[0]['slug']}"
    card = {
        "type": "draft",
        "id": draft_id,
        "title": f"Запись знаний: {', '.join(f['slug'] for f in norm)}",
        "content": "\n".join(lines),
    }
    return {"card": card, "payload": {"files": norm}}


def _update_index_knowledge(knowledge_root: Path) -> None:
    index = knowledge_root / "INDEX.md"
    lines = ["<!-- knowledge:start -->", "## Правила, принципы, инструменты (из диалога)", ""]
    for folder in ("rules", "principles", "tools"):
        d = knowledge_root / folder
        if d.exists():
            fs = sorted(f.name for f in d.glob("*.md"))
            if fs:
                lines.append(f"- `{folder}` — {len(fs)}: " +
                             ", ".join(f"{folder}/{f}" for f in fs))
    lines.append("<!-- knowledge:end -->")
    block = "\n".join(lines)
    text = index.read_text(encoding="utf-8") if index.exists() else "# База знаний\n"
    if "<!-- knowledge:start -->" in text and "<!-- knowledge:end -->" in text:
        pre = text.split("<!-- knowledge:start -->")[0]
        post = text.split("<!-- knowledge:end -->")[1]
        text = pre + block + post
    else:
        text = text.rstrip() + "\n\n" + block + "\n"
    index.write_text(text, encoding="utf-8")


def finalize_work_knowledge(knowledge_root: str | Path, files: list[dict],
                            confirm: bool = False, edits: str | None = None) -> dict:
    if not confirm:
        return {"ok": False, "error": "требуется подтверждение пользователя"}
    root = Path(knowledge_root)
    norm = normalize_work_files(files)
    written: list[str] = []
    for f in norm:
        folder, fname, text = _work_file_text(f["type"], f["slug"], f["content"])
        d = root / folder
        d.mkdir(parents=True, exist_ok=True)
        (d / fname).write_text(text, encoding="utf-8")
        written.append(f"knowledge/{folder}/{fname}")
    _update_index_knowledge(root)
    repo_root = root.parent
    folders = sorted({str(Path(w).parent) for w in written})
    commit = _git_commit(repo_root, folders + ["knowledge/INDEX.md"],
                         f"[agent] knowledge: {', '.join(f['slug'] for f in norm)}")
    report = (f"✅ Знания записаны: файлов {len(written)} "
              f"({', '.join(written)}), INDEX.md обновлён" +
              (f", коммит `{commit}`" if commit else ", коммит не создан") +
              (f". Правка пользователя учтена: «{edits[:120]}»" if edits else "") + ".")
    return {"ok": True, "files": written, "commit": commit, "report": report}


# --- этап 3.5: векторный поиск по базе знаний -------------------------------------

def _runtime_config() -> dict:
    """Ленивая загрузка config.yaml (пути индекса/эмбеддингов по умолчанию)."""
    try:
        from indexer import load_config
        return load_config()
    except Exception:  # noqa: BLE001
        return {}


def _default_knowledge_root() -> Path:
    cfg = _runtime_config()
    if cfg.get("knowledge_root"):
        return Path(cfg["knowledge_root"])
    return Path(__file__).resolve().parent.parent / "knowledge"


def _default_index_db_path() -> Path:
    cfg = _runtime_config()
    if cfg.get("index_db_path"):
        return Path(cfg["index_db_path"])
    return Path(__file__).resolve().parent.parent / "agent-brain" / "index.db"


def search_knowledge(query: str, k: int = 5, *,
                     index_db_path: str | Path | None = None,
                     embedding_client=None) -> list[dict]:
    """Гибридный поиск по базе знаний (вектор + FTS, RRF k_const=60).

    Возвращает список словарей с метаданными: chunk_id, path, chapter, content,
    score, source (fts|vec|both), book_slug.
    Индекс производный (agent-brain/index.db); если индекса нет — [].
    При недоступности эмбеддингов (нет ключа/сеть) — fallback на FTS-плечо.
    """
    query = (query or "").strip()
    if not query:
        return []
    try:
        k = max(1, int(k))
    except (TypeError, ValueError):
        k = 5
    db = Path(index_db_path) if index_db_path else _default_index_db_path()
    if not db.exists():
        return []

    from vector_store import SQLiteVecStore
    results = []
    with SQLiteVecStore(db) as store:
        if not store.stats().get("count"):
            return []
        qvec = None
        if embedding_client is None:
            try:
                cfg = _runtime_config()
                from embeddings import EmbeddingClient
                embedding_client = EmbeddingClient.from_config(cfg)
            except Exception as exc:  # noqa: BLE001
                print(f"[tools] search_knowledge: эмбеддинги недоступны ({exc}); "
                      f"fallback на FTS")
        if embedding_client is not None:
            try:
                qvec = embedding_client.embed([query])[0]
            except Exception as exc:  # noqa: BLE001
                print(f"[tools] search_knowledge: эмбеддинг запроса не получен ({exc}); "
                      f"fallback на FTS")
        if qvec is not None:
            try:
                results = store.search_hybrid(query, qvec, k)
            except Exception as exc:  # noqa: BLE001
                print(f"[tools] search_knowledge: гибридный поиск не удался ({exc}); "
                      f"fallback на FTS")
                results = store.search_fts(query, k)
        else:
            results = store.search_fts(query, k)
    return [
        {"chunk_id": r.chunk_id, "path": r.path, "chapter": r.chapter,
         "content": r.content, "score": r.score, "source": r.source,
         "book_slug": r.book_slug}
        for r in results
    ]


def read_knowledge(path: str, *, knowledge_root: str | Path | None = None) -> str:
    """Прочитать файл knowledge/ целиком (whitelist: только .md внутри knowledge/).

    Путь относительный, без выхода за пределы knowledge/ (никаких ``../``,
    абсолютных путей и не-.md файлов). Бросает ValueError/FileNotFoundError.
    """
    root = Path(knowledge_root) if knowledge_root else _default_knowledge_root()
    root = root.resolve()
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        raise ValueError("пустой путь")
    if raw.startswith(("/", "~")) or Path(raw).is_absolute():
        raise ValueError("разрешены только относительные пути внутри knowledge/")
    candidate = (root / raw).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError("путь выходит за пределы knowledge/")
    if candidate.suffix.lower() != ".md":
        raise ValueError("разрешены только .md файлы knowledge/")
    if not candidate.is_file():
        raise FileNotFoundError(f"файл не найден в knowledge/: {raw}")
    return candidate.read_text(encoding="utf-8")
