#!/usr/bin/env python3
"""Тесты этапа 3.3: chunking, index_file, reindex_all, события [index].

Эмбеддинги — фейковый клиент (детерминированные векторы, без сети).
Запуск:  python3 test_indexer.py
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from embeddings import EmbeddingError, EmbeddingUsage
from indexer import (
    CHUNK_MAX_TOKENS,
    chunk_markdown,
    derive_book_slug,
    estimate_tokens,
    index_file,
    reindex_all,
)
from vector_store import SQLiteVecStore


class FakeEmbeddingClient:
    """Фейковый EmbeddingClient: детерминированные векторы, usage-учёт, без сети."""

    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self.model = "text-embedding-3-small"
        self.last_usage = EmbeddingUsage(model=self.model)
        self.calls = 0
        self.texts_seen: list[str] = []

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        self.texts_seen.extend(texts)
        vectors = []
        for text in texts:
            digest = hashlib.sha256(text.encode("utf-8")).digest()
            vectors.append([digest[i] / 255.0 for i in range(self.dim)])
        tokens = sum(len(t.split()) for t in texts)
        self.last_usage = EmbeddingUsage(tokens=tokens, model=self.model,
                                         cost_usd=tokens / 1_000_000 * 0.02)
        return vectors


class FailingEmbeddingClient:
    """Клиент, который всегда падает на эмбеддингах (для проверки атомарности/fallback)."""

    def __init__(self, exc: Exception, *, dim: int = 8,
                 api_key_env: str | None = None) -> None:
        self.dim = dim
        self.model = "text-embedding-3-small"
        self.last_usage = EmbeddingUsage(model=self.model)
        self.exc = exc
        if api_key_env:
            self.api_key_env = api_key_env

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise self.exc


class ChunkMarkdownTests(unittest.TestCase):
    def test_sections_and_prefix(self) -> None:
        content = (
            "---\nbook: mehanika-demo\nstatus: draft\n---\n\n"
            "# Глава 1. Введение\n\n"
            "## Описание\n\nПервое предложение. Второе предложение.\n\n"
            "## Примеры\n\nПример расчёта рамы.\n"
        )
        chunks = chunk_markdown("books/mehanika-demo/01.md", content)
        self.assertEqual(len(chunks), 2)
        c0, c1 = chunks
        self.assertEqual(c0.book_slug, "mehanika-demo")
        self.assertEqual(c0.chapter, "Описание")
        self.assertTrue(c0.content.startswith("[mehanika-demo / Описание] "))
        self.assertIn("Первое предложение.", c0.content)
        self.assertEqual(c0.id, "books/mehanika-demo/01.md#0")
        self.assertEqual(c0.chunk_index, 0)
        self.assertEqual(c0.path, "books/mehanika-demo/01.md")
        self.assertEqual(c0.tokens, estimate_tokens(c0.content))
        self.assertEqual(c1.chapter, "Примеры")
        self.assertEqual(c1.id, "books/mehanika-demo/01.md#1")
        # frontmatter не попал в чанки
        self.assertNotIn("status: draft", c0.content)
        self.assertNotIn("---", c0.content)

    def test_frontmatter_defaults(self) -> None:
        content = "---\nbook: demo-book\nchapter: Глава-из-меты\n---\n\nТекст без заголовков."
        chunks = chunk_markdown("whatever/x.md", content)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].book_slug, "demo-book")
        # для вступительного текста без заголовка берётся chapter из frontmatter
        # (здесь заголовков нет — chapter не задан у секции, но prefix содержит книгу)
        self.assertTrue(chunks[0].content.startswith("[demo-book"))

    def test_no_headers_and_empty(self) -> None:
        self.assertEqual(chunk_markdown("books/b1/x.md", ""), [])
        self.assertEqual(chunk_markdown("books/b1/x.md", "---\ntype: rule\n---\n"), [])
        chunks = chunk_markdown("books/b1/x.md", "Просто текст без заголовков.")
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].book_slug, "b1")
        self.assertEqual(chunks[0].chapter, "")
        self.assertEqual(chunks[0].content, "[b1] Просто текст без заголовков.")

    def test_code_block_headers_ignored(self) -> None:
        content = "## Код\n\n```\n## это не заголовок\necho hi\n```\n"
        chunks = chunk_markdown("books/b1/code.md", content)
        self.assertEqual(len(chunks), 1)
        self.assertEqual(chunks[0].chapter, "Код")
        self.assertIn("## это не заголовок", chunks[0].content)

    def test_long_section_chunking_and_overlap(self) -> None:
        sentences = [
            f"Предложение номер {i} рассказывает про армирование плиты перекрытия."
            for i in range(1, 161)
        ]
        content = "# Книга\n\n## Большой раздел\n\n" + " ".join(sentences)
        chunks = chunk_markdown("books/demo/big.md", content)
        self.assertGreaterEqual(len(chunks), 3)
        for ch in chunks:
            self.assertEqual(ch.book_slug, "demo")
            self.assertEqual(ch.chapter, "Большой раздел")
            self.assertTrue(ch.content.startswith("[demo / Большой раздел] "))
            self.assertLessEqual(ch.tokens, CHUNK_MAX_TOKENS)
        # «серединные» чанки — в диапазоне 500–800 токенов
        for ch in chunks[:-1]:
            self.assertGreaterEqual(ch.tokens, 500)
        # перекрытие: хвостовые слова чанка i являются началом чанка i+1
        for a, b in zip(chunks, chunks[1:]):
            body_a = a.content.split("] ", 1)[1]
            body_b = b.content.split("] ", 1)[1]
            wa, wb = body_a.split(), body_b.split()
            overlap = 0
            for k in range(1, min(len(wa), len(wb)) + 1):
                if wa[-k:] == wb[:k]:
                    overlap = k
            self.assertGreaterEqual(overlap, 8)  # хотя бы одно предложение
            overlap_tokens = estimate_tokens(" ".join(wb[:overlap]))
            self.assertGreaterEqual(overlap_tokens, int(a.tokens * 0.05))
            self.assertLessEqual(overlap_tokens, int(a.tokens * 0.25))

    def test_derive_book_slug(self) -> None:
        self.assertEqual(derive_book_slug("books/mehanika-demo/01-glava.md"), "mehanika-demo")
        self.assertEqual(derive_book_slug("rules/seysmicheskiy-shov.md"), "seysmicheskiy-shov")
        self.assertEqual(derive_book_slug("decisions.md"), "decisions")


class IndexFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "knowledge"
        self.root.mkdir()
        self.store = SQLiteVecStore(Path(self.tmp.name) / "index.db", dim=8)
        self.emb = FakeEmbeddingClient(dim=8)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _write(self, rel: str, text: str) -> Path:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        return p

    def test_index_file_and_idempotency(self) -> None:
        content = (
            "---\nbook: demo\n---\n\n# Глава\n\n"
            "## Армирование\n\nАрматура плиты перекрытия подбирается по СП 63.13330.2018.\n"
        )
        f = self._write("books/demo/01.md", content)
        res = index_file(self.store, self.emb, f, knowledge_root=self.root)
        self.assertEqual(res["path"], "books/demo/01.md")
        self.assertEqual(res["chunks"], 1)
        self.assertGreater(res["tokens"], 0)
        self.assertAlmostEqual(res["cost_usd"], res["tokens"] / 1_000_000 * 0.02, places=10)
        self.assertEqual(self.store.stats()["count"], 1)

        # эмбеддинги — по оригинальному content (с префиксом, не стеммированному)
        self.assertTrue(self.emb.texts_seen[0].startswith("[demo / Армирование] "))
        self.assertIn("Арматура", self.emb.texts_seen[0])

        # FTS с морфологией: «арматуры» находит «Арматура»
        fts = self.store.search_fts("арматуры для плиты", 5)
        self.assertTrue(fts)
        self.assertEqual(fts[0].path, "books/demo/01.md")
        # код СП находится
        self.assertTrue(self.store.search_fts("СП 63.13330.2018", 5))

        # векторный поиск (эмбеддинг запроса тем же фейковым клиентом)
        qvec = self.emb.embed(["армирование плиты"])[0]
        vec = self.store.search_vector(qvec, 5)
        self.assertTrue(vec)
        self.assertEqual(vec[0].path, "books/demo/01.md")

        # повторная индексация идемпотентна
        index_file(self.store, self.emb, f, knowledge_root=self.root)
        self.assertEqual(self.store.stats()["count"], 1)

    def test_file_shrinks_old_chunks_removed(self) -> None:
        f = self._write("books/demo/02.md",
                        "## Раздел 1\n\nТекст один про фундамент.\n\n"
                        "## Раздел 2\n\nТекст два про кровлю.\n")
        res = index_file(self.store, self.emb, f, knowledge_root=self.root)
        self.assertEqual(res["chunks"], 2)
        self.assertEqual(self.store.stats()["count"], 2)
        f.write_text("## Раздел 1\n\nОстался только один раздел.\n", encoding="utf-8")
        res2 = index_file(self.store, self.emb, f, knowledge_root=self.root)
        self.assertEqual(res2["chunks"], 1)
        self.assertEqual(self.store.stats()["count"], 1)
        self.assertEqual(self.store.search_fts("кровлю", 5), [])

    def test_empty_file_gives_no_chunks(self) -> None:
        f = self._write("books/demo/empty.md", "---\ntype: book-chapter\n---\n")
        res = index_file(self.store, self.emb, f, knowledge_root=self.root)
        self.assertEqual(res["chunks"], 0)
        self.assertEqual(self.store.stats()["count"], 0)


class ReindexAllTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "knowledge"
        (self.root / "books" / "demo").mkdir(parents=True)
        (self.root / "rules").mkdir(parents=True)

        (self.root / "INDEX.md").write_text("# INDEX\n\nкарта памяти\n", encoding="utf-8")
        (self.root / "books" / "demo" / "glava.md").write_text(
            "---\nbook: demo\n---\n\n# Глава 1\n\n"
            "## Описание\n\nАрматура плиты перекрытия по СП 20.13330.\n\n"
            "## Примеры\n\nПример расчёта рамы.\n", encoding="utf-8")
        (self.root / "rules" / "shov.md").write_text(
            "---\ntype: rule\n---\n\n# shov\n\n"
            "## Описание\n\nДеформационные швы армируются и герметизируются.\n",
            encoding="utf-8")
        (self.root / "decisions.md").write_text(
            "# Журнал решений\n\nПравила, которые агент применяет.\n", encoding="utf-8")

        # мини-БД CRM с таблицами users/events
        self.crm_db = base / "crm.db"
        con = sqlite3.connect(str(self.crm_db))
        con.executescript("""
            CREATE TABLE users(id INTEGER PRIMARY KEY, role TEXT);
            CREATE TABLE events(id INTEGER PRIMARY KEY AUTOINCREMENT,
                                user_id INTEGER, body TEXT NOT NULL, created TEXT NOT NULL);
            INSERT INTO users(role) VALUES ('agent');
        """)
        con.commit()
        con.close()

        self.store = SQLiteVecStore(base / "index.db", dim=8)
        self.emb = FakeEmbeddingClient(dim=8)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _events(self) -> list[str]:
        con = sqlite3.connect(str(self.crm_db))
        try:
            return [r[0] for r in con.execute("SELECT body FROM events ORDER BY id")]
        finally:
            con.close()

    def test_reindex_all_and_events(self) -> None:
        summary = reindex_all(self.store, self.emb, self.root, events_db=self.crm_db)
        # 3 файла индексируются, INDEX.md пропущен
        self.assertEqual(summary["files"], 3)
        self.assertEqual(summary["skipped"], 1)
        # demo: 2 chunk'а, shov: 1, decisions: 1
        self.assertEqual(summary["chunks"], 4)
        self.assertGreater(summary["tokens"], 0)
        self.assertGreater(summary["cost_usd"], 0)
        self.assertEqual(summary["model"], "text-embedding-3-small")
        self.assertEqual(self.store.stats()["count"], 4)
        self.assertTrue(self.store.stats()["last_indexed"])

        # INDEX.md не попал в индекс
        self.assertEqual(self.store.search_fts("карта памяти", 5), [])

        # событие [index] в events с count/tokens/cost
        events = self._events()
        self.assertEqual(len(events), 1)
        body = events[0]
        self.assertTrue(body.startswith("[index] reindex "))
        for token in ("files=3", "count=4", "tokens=", "cost_usd=", "model="):
            self.assertIn(token, body)

        # idempotent: повторный запуск — те же цифры, событий становится 2
        summary2 = reindex_all(self.store, self.emb, self.root, events_db=self.crm_db)
        self.assertEqual(summary2["files"], 3)
        self.assertEqual(summary2["chunks"], 4)
        self.assertEqual(self.store.stats()["count"], 4)
        self.assertEqual(len(self._events()), 2)

    def test_stale_files_removed_on_reindex(self) -> None:
        reindex_all(self.store, self.emb, self.root)
        self.assertEqual(self.store.stats()["count"], 4)
        # удалили файл — после пересборки его чанки исчезают
        (self.root / "rules" / "shov.md").unlink()
        summary = reindex_all(self.store, self.emb, self.root)
        self.assertEqual(summary["files"], 2)
        self.assertEqual(summary["chunks"], 3)
        self.assertEqual(self.store.stats()["count"], 3)
        self.assertEqual(self.store.search_fts("деформационные швы", 5), [])

    def test_reindex_fts_only_mode(self) -> None:
        summary = reindex_all(self.store, self.emb, self.root, fts_only=True)
        self.assertTrue(summary["fts_only"])
        self.assertEqual(summary["model"], "fts-only")
        self.assertEqual(summary["chunks"], 4)
        self.assertEqual(summary["tokens"], 0)
        self.assertEqual(summary["cost_usd"], 0.0)
        st = self.store.stats()
        self.assertEqual(st["count"], 4)
        self.assertEqual(st["fts_count"], 4)
        self.assertEqual(st["vec_count"], 0)
        self.assertEqual(st["model"], "fts-only")
        # FTS-поиск работает, гибридный не падает при пустом vec_chunks
        fts = self.store.search_fts("деформационные швы", 5)
        self.assertTrue(fts)
        self.assertEqual(fts[0].source, "fts")
        hyb = self.store.search_hybrid("деформационные швы", [0.1] * 8, 5)
        self.assertTrue(hyb)
        self.assertTrue(all(r.source == "fts" for r in hyb))

    def test_reindex_auto_fts_when_key_missing_preserves_index(self) -> None:
        # сначала обычный индекс с эмбеддингами
        reindex_all(self.store, self.emb, self.root)
        self.assertEqual(self.store.stats()["vec_count"], 4)
        # клиент без ключа в ENV: auto-detect → FTS-only, индекс не обнуляется
        env_key = "TEST_EMB_MISSING_KEY"
        os.environ.pop(env_key, None)
        failing = FailingEmbeddingClient(EmbeddingError("нет ключа"), api_key_env=env_key)
        summary = reindex_all(self.store, failing, self.root)
        self.assertTrue(summary["fts_only"])
        self.assertEqual(summary["chunks"], 4)
        self.assertEqual(self.store.stats()["count"], 4)
        self.assertEqual(self.store.stats()["vec_count"], 0)
        self.assertEqual(self.store.stats()["model"], "fts-only")
        self.assertTrue(self.store.search_fts("деформационные швы", 5))

    def test_reindex_embedding_error_falls_back_to_fts(self) -> None:
        env_key = "TEST_EMB_PRESENT_KEY"
        os.environ[env_key] = "dummy"
        try:
            failing = FailingEmbeddingClient(EmbeddingError("HTTP 402"),
                                             api_key_env=env_key)
            summary = reindex_all(self.store, failing, self.root)
        finally:
            os.environ.pop(env_key, None)
        self.assertTrue(summary["fts_only"])
        self.assertEqual(summary["model"], "fts-only")
        self.assertEqual(self.store.stats()["count"], 4)
        self.assertEqual(self.store.stats()["vec_count"], 0)
        self.assertTrue(self.store.search_fts("деформационные швы", 5))

    def test_reindex_error_keeps_old_index_atomic(self) -> None:
        # старый индекс с эмбеддингами
        reindex_all(self.store, self.emb, self.root)
        old_last = self.store.stats()["last_indexed"]
        self.assertEqual(self.store.stats()["count"], 4)
        self.assertEqual(self.store.stats()["vec_count"], 4)
        # не-эмбеддинговая ошибка (например, сбой чтения/записи) — старый индекс цел
        broken = FailingEmbeddingClient(RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            reindex_all(self.store, broken, self.root)
        st = self.store.stats()
        self.assertEqual(st["count"], 4)
        self.assertEqual(st["vec_count"], 4)
        self.assertEqual(st["last_indexed"], old_last)
        self.assertTrue(self.store.search_fts("деформационные швы", 5))
        # временная БД и её sidecar-файлы убраны
        base = Path(self.tmp.name)
        leftovers = [p.name for p in base.iterdir() if ".new" in p.name]
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
