#!/usr/bin/env python3
"""Тесты этапа 3.1: окружение, SQLiteVecStore (sqlite-vec + FTS5), RRF.

Запуск:  python3 test_vector_store.py
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import vector_store
from vector_store import (
    Chunk,
    Result,
    SQLiteVecStore,
    VectorStore,
    VectorStoreError,
    check_environment,
    rrf_fuse,
)


class EnvTests(unittest.TestCase):
    def test_check_environment(self) -> None:
        info = check_environment()
        self.assertTrue(info["fts5"])
        self.assertTrue(info["pystemmer"])
        self.assertIn("sqlite_vec", info)
        self.assertTrue(str(info["sqlite_vec"]).startswith("v"))


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "index.db"
        self.store = SQLiteVecStore(self.db, dim=4)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    @staticmethod
    def _chunks() -> list[Chunk]:
        return [
            Chunk(id="a#0", path="a.md", content="Арматура плиты перекрытия",
                  stemmed_content="арматур плит перекрыт", book_slug="book-a",
                  chapter="Глава 1", chunk_index=0, tokens=5,
                  embedding=[1.0, 0.0, 0.0, 0.0]),
            Chunk(id="b#0", path="b.md", content="Сейсмический шов",
                  stemmed_content="сейсмическ шов", book_slug="book-b",
                  chapter="Глава 2", chunk_index=0, tokens=4,
                  embedding=[0.0, 1.0, 0.0, 0.0]),
            Chunk(id="c#0", path="b.md", content="ГОСТ 27751 надёжность",
                  stemmed_content="гост 27751 надежн", book_slug="book-b",
                  chapter="Глава 3", chunk_index=1, tokens=5,
                  embedding=[0.7, 0.7, 0.0, 0.0]),
        ]

    def test_interface_is_subclass(self) -> None:
        self.assertIsInstance(self.store, VectorStore)

    def test_schema_and_stats(self) -> None:
        st = self.store.stats()
        self.assertEqual(st["count"], 0)
        self.assertEqual(st["model"], vector_store.DEFAULT_MODEL)
        self.assertEqual(st["dim"], 4)
        self.assertEqual(st["stemmer"], "russian")
        self.assertIn("last_indexed", st)
        self.assertIn("size_mb", st)
        names = {r[0] for r in self.store._con.execute(
            "SELECT name FROM sqlite_master WHERE type IN ('table','view')").fetchall()}
        for table in ("chunks", "vec_chunks", "chunks_fts", "index_meta"):
            self.assertIn(table, names)

    def test_upsert_and_idempotency(self) -> None:
        self.store.upsert(self._chunks())
        self.assertEqual(self.store.stats()["count"], 3)
        # повторный upsert тех же id не плодит дубли
        self.store.upsert(self._chunks())
        self.assertEqual(self.store.stats()["count"], 3)

    def test_search_fts(self) -> None:
        self.store.upsert(self._chunks())
        res = self.store.search_fts("арматур плит", 5)
        self.assertTrue(res)
        self.assertEqual(res[0].chunk_id, "a#0")
        self.assertEqual(res[0].source, "fts")
        self.assertEqual(res[0].path, "a.md")
        # коды сохраняются и находятся
        res2 = self.store.search_fts("гост 27751", 5)
        self.assertEqual(res2[0].chunk_id, "c#0")
        # пустой/бессмысленный запрос — пустой список
        self.assertEqual(self.store.search_fts("   ", 5), [])

    def test_search_vector(self) -> None:
        self.store.upsert(self._chunks())
        res = self.store.search_vector([0.0, 1.0, 0.0, 0.0], 3)
        self.assertEqual(res[0].chunk_id, "b#0")
        self.assertEqual(res[0].source, "vec")
        self.assertGreater(res[0].score, 0.99)

    def test_search_hybrid_rrf(self) -> None:
        self.store.upsert(self._chunks())
        res = self.store.search_hybrid("арматур плит", [1.0, 0.0, 0.0, 0.0], 5)
        ids = [r.chunk_id for r in res]
        self.assertIn("a#0", ids)
        top = res[0]
        self.assertEqual(top.chunk_id, "a#0")
        self.assertEqual(top.source, "both")
        # RRF: 1/(60+1) + 1/(60+1)
        self.assertAlmostEqual(top.score, round(2 / 61, 6), places=5)

    def test_search_hybrid_without_vectors(self) -> None:
        # FTS-only чанки: без эмбеддингов (vec_chunks пуст)
        chunks = [
            Chunk(id="f#0", path="f.md", content="Деформационные швы армируются",
                  stemmed_content="деформацион швы армир", book_slug="b",
                  chapter="Описание", chunk_index=0, tokens=4, embedding=None),
        ]
        self.store.upsert(chunks)
        st = self.store.stats()
        self.assertEqual(st["count"], 1)
        self.assertEqual(st["fts_count"], 1)
        self.assertEqual(st["vec_count"], 0)
        # гибридный поиск не падает и возвращает FTS-результат
        res = self.store.search_hybrid("деформационные швы", [1.0, 0.0, 0.0, 0.0], 5)
        self.assertTrue(res)
        self.assertEqual(res[0].chunk_id, "f#0")
        self.assertEqual(res[0].source, "fts")
        # embedding=None — тоже только FTS
        res2 = self.store.search_hybrid("деформационные швы", None, 5)
        self.assertEqual([r.chunk_id for r in res2], ["f#0"])

    def test_stats_count_ignores_stale_meta(self) -> None:
        self.store.set_meta(count="8")
        self.assertEqual(self.store.stats()["count"], 0)

    def test_delete_by_path(self) -> None:
        self.store.upsert(self._chunks())
        self.store.delete_by_path("b.md")
        self.assertEqual(self.store.stats()["count"], 1)
        self.assertEqual(self.store.search_fts("сейсмическ шов", 5), [])
        res = self.store.search_vector([0.0, 1.0, 0.0, 0.0], 4)
        self.assertEqual([r.chunk_id for r in res], ["a#0"])

    def test_persistence(self) -> None:
        self.store.upsert(self._chunks())
        self.store.set_meta(last_indexed="2026-12-16 00:00:00")
        self.store.close()
        again = SQLiteVecStore(self.db, dim=4)
        try:
            self.assertEqual(again.stats()["count"], 3)
            self.assertEqual(again.stats()["last_indexed"], "2026-12-16 00:00:00")
            self.assertEqual(again.search_fts("сейсмическ шов", 3)[0].chunk_id, "b#0")
        finally:
            again.close()

    def test_dim_mismatch(self) -> None:
        with self.assertRaises(VectorStoreError):
            self.store.search_vector([1.0, 0.0], 3)
        bad = Chunk(id="x", path="x.md", content="x", stemmed_content="x",
                    embedding=[1.0, 2.0])
        with self.assertRaises(VectorStoreError):
            self.store.upsert([bad])


class RrfTests(unittest.TestCase):
    def test_rrf_sources_and_scores(self) -> None:
        fts = [Result("a", "a.md", "", "", 1.0, "fts"),
               Result("b", "b.md", "", "", 0.9, "fts")]
        vec = [Result("b", "b.md", "", "", 0.99, "vec"),
               Result("c", "c.md", "", "", 0.9, "vec")]
        out = rrf_fuse(fts, vec, 5)
        by_id = {r.chunk_id: r for r in out}
        self.assertEqual(by_id["a"].source, "fts")
        self.assertEqual(by_id["b"].source, "both")
        self.assertEqual(by_id["c"].source, "vec")
        self.assertAlmostEqual(by_id["b"].score, round(1 / 62 + 1 / 61, 6), places=5)
        self.assertEqual(out[0].chunk_id, "b")


if __name__ == "__main__":
    unittest.main(verbosity=2)
