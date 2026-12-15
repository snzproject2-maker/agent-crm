#!/usr/bin/env python3
"""Индексация knowledge/ в векторный индекс (chunking → стемминг → эмбеддинги).

Производный слой: источник истины — файлы knowledge/*.md. Индекс — отдельный
файл agent-brain/index.db (sqlite-vec + FTS5), пересобирается командой.

CLI:
    python3 indexer.py --reindex              # полная пересборка индекса knowledge/
    python3 indexer.py --file <path>          # один файл (относительно knowledge/ или абсолютный)
    python3 indexer.py --reindex --config PATH

Учёт: файлов, чанков, токенов эмбеддингов, стоимость
(text-embedding-3-small: $0.02 / 1M токенов — embeddings.cost_per_1m_usd в config.yaml).
Логирование: stdout + таблица events CRM с тегом [index].
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import datetime
from pathlib import Path

import yaml

import audit
from embeddings import EmbeddingClient, EmbeddingError
from morphology import stem_text
from vector_store import Chunk, SQLiteVecStore, VectorStore

# --- параметры чанкинга -------------------------------------------------------
CHUNK_MIN_TOKENS = 500   # нижняя граница целевого размера чанка
CHUNK_MAX_TOKENS = 800   # верхняя граница размера чанка
OVERLAP_RATIO = 0.12     # перекрытие соседних чанков (10–15 %)
CHARS_PER_TOKEN = 4      # грубая оценка: 1 токен ≈ 4 символа

_HEADER_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*#*\s*$")


# ---------------------------------------------------------------------------
# Токены / frontmatter / slug
# ---------------------------------------------------------------------------

def estimate_tokens(text: str) -> int:
    """Грубая оценка числа токенов: 1 токен ≈ 4 символа."""
    if not text:
        return 0
    return max(1, (len(text) + CHARS_PER_TOKEN - 1) // CHARS_PER_TOKEN)


def _split_frontmatter(content: str) -> tuple[dict, str]:
    """Отделить YAML-frontmatter (--- ... ---) от тела markdown."""
    if content.startswith("---"):
        m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", content, re.S)
        if m:
            meta: dict = {}
            try:
                loaded = yaml.safe_load(m.group(1))
                if isinstance(loaded, dict):
                    meta = loaded
            except yaml.YAMLError:
                meta = {}
            return meta, content[m.end():]
    return {}, content


def derive_book_slug(path: str | Path) -> str:
    """book_slug из пути: ``books/<slug>/...`` → ``<slug>``; иначе каталог или имя файла."""
    p = Path(path)
    parts = p.parts
    for i, part in enumerate(parts):
        if part == "books" and i + 1 < len(parts) - 1:
            return parts[i + 1]
    if len(parts) >= 3:  # есть каталог перед файлом (например rules/file.md)
        return parts[-2]
    return p.stem


# ---------------------------------------------------------------------------
# Разбиение markdown на секции и чанки
# ---------------------------------------------------------------------------

def _clean_heading(text: str) -> str:
    return re.sub(r"[*_`]+", "", text).strip()


def _flush_section(sections: list[tuple[str | None, str]],
                   title: str | None, lines: list[str]) -> None:
    text = "\n".join(lines).strip()
    if text:
        sections.append((title, text))


def _split_sections(body: str) -> list[tuple[str | None, str]]:
    """Разбить markdown-тело на секции по заголовкам #/##/###.

    Возвращает список (заголовок, текст секции); секции без текста
    пропускаются. Заголовки внутри блоков кода ``` игнорируются.
    """
    sections: list[tuple[str | None, str]] = []
    cur_title: str | None = None
    cur_lines: list[str] = []
    in_code = False
    for line in body.splitlines():
        if line.strip().startswith("```"):
            in_code = not in_code
        m = None if in_code else _HEADER_RE.match(line)
        if m:
            _flush_section(sections, cur_title, cur_lines)
            cur_title = _clean_heading(m.group(2))
            cur_lines = []
        else:
            cur_lines.append(line)
    _flush_section(sections, cur_title, cur_lines)
    return sections


def _split_sentences(text: str) -> list[str]:
    """Разбить текст на предложения/строки (по .!?… и переводам строк)."""
    parts = re.split(r"(?<=[.!?…])\s+|\n+", text)
    return [p.strip() for p in parts if p and p.strip()]


def _split_long(sentence: str, max_chars: int) -> list[str]:
    """Разрезать слишком длинное предложение по границам слов."""
    if len(sentence) <= max_chars:
        return [sentence]
    out: list[str] = []
    cur = ""
    for word in sentence.split():
        if cur and len(cur) + 1 + len(word) > max_chars:
            out.append(cur)
            cur = word
        else:
            cur = (cur + " " + word) if cur else word
    if cur:
        out.append(cur)
    return out


def _chunk_section(text: str, *, max_tokens: int = CHUNK_MAX_TOKENS,
                   overlap_ratio: float = OVERLAP_RATIO) -> list[str]:
    """Нарезать текст секции на куски ≤ max_tokens с перекрытием ~overlap_ratio."""
    max_chars = max_tokens * CHARS_PER_TOKEN
    sentences: list[str] = []
    for s in _split_sentences(text):
        sentences.extend(_split_long(s, max_chars))

    chunks: list[str] = []
    cur: list[str] = []
    cur_tokens = 0
    pending_new = False
    for s in sentences:
        st = estimate_tokens(s)
        if cur and cur_tokens + st > max_tokens:
            chunks.append(" ".join(cur))
            # перекрытие: хвост текущего чанка (~overlap_ratio его размера)
            budget = max(1, int(cur_tokens * overlap_ratio))
            tail: list[str] = []
            tt = 0
            for x in reversed(cur):
                xt = estimate_tokens(x)
                if tt + xt > budget:
                    break
                tail.insert(0, x)
                tt += xt
            if tt + st > max_tokens:  # с хвостом предложение не влезает — без перекрытия
                tail, tt = [], 0
            cur, cur_tokens = tail, tt
            pending_new = False
        cur.append(s)
        cur_tokens += st
        pending_new = True
    if cur and pending_new:
        chunks.append(" ".join(cur))
    return chunks


def _context_prefix(book_slug: str, chapter: str) -> str:
    """Контекстный префикс чанка: ``[<book_slug> / <chapter>]``."""
    if book_slug and chapter:
        return f"[{book_slug} / {chapter}]"
    if book_slug:
        return f"[{book_slug}]"
    if chapter:
        return f"[{chapter}]"
    return ""


def chunk_markdown(path: str, content: str, book_slug: str | None = None,
                   chapter: str | None = None) -> list[Chunk]:
    """Разбить markdown-файл на чанки :class:`Chunk` с контекстным префиксом.

    Разбиение: секции по заголовкам #/##/###, внутри секции — по предложениям
    до CHUNK_MAX_TOKENS токенов с перекрытием OVERLAP_RATIO (10–15 %).
    Каждый чанк: ``content = "[<book_slug> / <chapter>] <текст>"``.
    """
    meta, body = _split_frontmatter(content or "")
    if not body.strip():
        return []
    book = str(book_slug or meta.get("book") or derive_book_slug(path) or "").strip()
    default_chapter = str(chapter or meta.get("chapter") or "").strip()

    chunks: list[Chunk] = []
    for title, text in _split_sections(body):
        sec_chapter = (title or default_chapter).strip()
        prefix = _context_prefix(book, sec_chapter)
        prefix_tokens = estimate_tokens(prefix) if prefix else 0
        budget = max(100, CHUNK_MAX_TOKENS - prefix_tokens - 2)
        for part in _chunk_section(text, max_tokens=budget):
            full = (prefix + " " + part).strip() if prefix else part
            chunks.append(Chunk(
                id=f"{path}#{len(chunks)}",
                path=str(path),
                content=full,
                stemmed_content="",
                book_slug=book,
                chapter=sec_chapter,
                chunk_index=len(chunks),
                tokens=estimate_tokens(full),
                embedding=None,
            ))
    return chunks


# ---------------------------------------------------------------------------
# Индексация файлов
# ---------------------------------------------------------------------------

def index_file(store: VectorStore, embedding_client: EmbeddingClient,
               path: str | Path, *, knowledge_root: str | Path | None = None) -> dict:
    """Проиндексировать один markdown-файл (идемпотентно).

    Порядок: прочитать → chunk_markdown → эмбеддинги (по оригинальному content) →
    удалить старые чанки этого path → upsert (chunks + stemmed_content + vec_chunks).
    """
    p = Path(path)
    root = Path(knowledge_root).resolve() if knowledge_root is not None else None
    if not p.is_absolute() and root is not None:
        p = root / p
    p = p.resolve()
    content = p.read_text(encoding="utf-8")

    if root is not None:
        try:
            rel = p.relative_to(root).as_posix()
        except ValueError:
            rel = p.as_posix()
    else:
        rel = p.as_posix()

    chunks = chunk_markdown(rel, content)
    if not chunks:
        store.delete_by_path(rel)
        return {"path": rel, "chunks": 0, "tokens": 0, "cost_usd": 0.0,
                "model": getattr(embedding_client, "model", "")}

    texts = [c.content for c in chunks]
    vectors = embedding_client.embed(texts)
    usage = embedding_client.last_usage
    for ch, vec in zip(chunks, vectors):
        ch.embedding = vec
        ch.stemmed_content = stem_text(ch.content)

    store.delete_by_path(rel)
    store.upsert(chunks)
    return {"path": rel, "chunks": len(chunks), "tokens": usage.tokens,
            "cost_usd": usage.cost_usd, "model": usage.model}


def _emit_event(events_db: str | Path | None, event_type: str, payload: dict) -> None:
    """Записать событие [index] в events CRM (ошибки аудита не валят индексацию)."""
    if not events_db:
        return
    try:
        audit.log_index_event(events_db, event_type, payload=payload)
    except Exception as exc:  # noqa: BLE001
        print(f"WARN: не удалось записать событие [index] в events: {exc}")


def reindex_all(store: VectorStore, embedding_client: EmbeddingClient,
                knowledge_root: str | Path, *,
                events_db: str | Path | None = None) -> dict:
    """Полная пересборка индекса по всем .md в knowledge/ (INDEX.md пропускается)."""
    root = Path(knowledge_root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"knowledge root не найден: {root}")

    t0 = time.monotonic()
    all_md = sorted(root.rglob("*.md"))
    files = [p for p in all_md if p.name.upper() != "INDEX.MD"]
    skipped = len(all_md) - len(files)
    store.clear()

    total_chunks = 0
    total_tokens = 0
    total_cost = 0.0
    model = getattr(embedding_client, "model", "")
    for f in files:
        res = index_file(store, embedding_client, f, knowledge_root=root)
        total_chunks += res["chunks"]
        total_tokens += res["tokens"]
        total_cost += res["cost_usd"]
        if res["model"]:
            model = res["model"]
        print(f"  {res['chunks']:>3} чанк(ов) | {res['tokens']:>6} ток. | {res['path']}")

    elapsed_ms = int((time.monotonic() - t0) * 1000)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    meta_upd: dict = {"last_indexed": now, "count": total_chunks, "model": model}
    dim = getattr(embedding_client, "dim", None)
    if dim:
        meta_upd["dim"] = dim
    store.set_meta(**meta_upd)

    summary = {
        "files": len(files),
        "skipped": skipped,
        "chunks": total_chunks,
        "tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "model": model,
        "elapsed_ms": elapsed_ms,
        "last_indexed": now,
    }
    _emit_event(events_db, "reindex", {
        "files": summary["files"], "count": summary["chunks"],
        "tokens": summary["tokens"], "cost_usd": summary["cost_usd"],
        "model": summary["model"], "elapsed_ms": elapsed_ms,
    })
    return summary


# ---------------------------------------------------------------------------
# Конфиг и CLI
# ---------------------------------------------------------------------------

def load_config(config_path: str | Path | None = None) -> dict:
    """Загрузить config.yaml рантайма и разрешить пути относительно него."""
    path = Path(config_path) if config_path else Path(__file__).resolve().parent / "config.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    base = path.resolve().parent
    cfg["knowledge_root"] = str((base / (cfg.get("knowledge") or {}).get("root", "../knowledge")).resolve())
    cfg["index_db_path"] = str((base / (cfg.get("index") or {}).get("db_path", "../agent-brain/index.db")).resolve())
    crm_db = (cfg.get("crm") or {}).get("db_path")
    cfg["crm_db_path"] = str((base / crm_db).resolve()) if crm_db else None
    return cfg


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Индексация knowledge/ в векторный индекс (sqlite-vec + FTS5)")
    ap.add_argument("--reindex", action="store_true",
                    help="полная пересборка индекса knowledge/")
    ap.add_argument("--file", metavar="PATH",
                    help="проиндексировать один файл (.md)")
    ap.add_argument("--config", metavar="PATH",
                    help="путь к config.yaml (по умолчанию — рядом с indexer.py)")
    args = ap.parse_args(argv)
    if not args.reindex and not args.file:
        ap.print_help()
        return 2

    cfg = load_config(args.config)
    knowledge_root = Path(cfg["knowledge_root"])
    emb = EmbeddingClient.from_config(cfg)
    stemmer = (cfg.get("morphology") or {}).get("stemmer", "russian")

    store = SQLiteVecStore(cfg["index_db_path"], model=emb.model, dim=emb.dim,
                           stemmer=stemmer)
    try:
        if args.reindex:
            print(f"Полная пересборка индекса: knowledge={knowledge_root}")
            print(f"  индекс: {cfg['index_db_path']}")
            summary = reindex_all(store, emb, knowledge_root,
                                  events_db=cfg.get("crm_db_path"))
            print("Итог:", json.dumps(summary, ensure_ascii=False))
            return 0

        res = index_file(store, emb, args.file, knowledge_root=knowledge_root)
        print("Файл:", json.dumps(res, ensure_ascii=False))
        _emit_event(cfg.get("crm_db_path"), "file", {
            "path": res["path"], "chunks": res["chunks"],
            "tokens": res["tokens"], "cost_usd": res["cost_usd"],
            "model": res["model"],
        })
        return 0
    except (EmbeddingError, FileNotFoundError) as exc:
        print(f"ОШИБКА: {exc}", file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
