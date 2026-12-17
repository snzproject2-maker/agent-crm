#!/usr/bin/env python3
"""Тесты этапа 3.5: tools search_knowledge/read_knowledge, контекст, промпты, аудит.

Запуск:  python3 test_runtime_tools.py
"""
from __future__ import annotations

import hashlib
import math
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

import context_builder
import main as runtime_main
import tools
from embeddings import EmbeddingUsage
from indexer import reindex_all
from llm_client import LLMClient
from morphology import stem_text
from vector_store import SQLiteVecStore

# --- фейковые эмбеддинги (dim=1536, концепты как в test_search) --------------------
CONCEPT_STEMS: dict[int, set[str]] = {
    0: {"арматур", "армирован", "армирова", "стержн"},
    1: {"плит", "перекрыт", "панел", "монолитн"},
    2: {"снегов", "нагрузк", "воздейств", "покрыт"},
    3: {"надежн", "конструкц", "гост", "отказ"},
    4: {"шов", "деформационн", "герметизац"},
}


def concept_embed(text: str, dim: int = 1536) -> list[float]:
    vec = [0.0] * dim
    for token in stem_text(text).split():
        for axis, stems in CONCEPT_STEMS.items():
            if token in stems:
                vec[axis] += 1.0
    if not any(vec):
        h = hashlib.sha256(text.encode("utf-8")).digest()
        for i in range(8):
            vec[100 + i] = ((h[i] / 255.0) - 0.5) * 0.01
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


class FakeEmbeddingClient:
    """Фейковый EmbeddingClient: детерминированные концепт-эмбеддинги (1536)."""

    def __init__(self, dim: int = 1536) -> None:
        self.dim = dim
        self.model = "text-embedding-3-small"
        self.calls = 0
        self.last_usage = EmbeddingUsage(model=self.model)

    def embed(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        tokens = sum(len(t.split()) for t in texts)
        self.last_usage = EmbeddingUsage(tokens=tokens, model=self.model,
                                         cost_usd=tokens / 1_000_000 * 0.02)
        return [concept_embed(t, self.dim) for t in texts]


SP20_MD = ("---\ntype: rule\n---\n\n# СП 20.13330\n\n"
           "## Нагрузки\n\nСП 20.13330.2016 Нагрузки и воздействия. "
           "Снеговые нагрузки на покрытия зданий.\n")
SHOV_MD = ("---\ntype: rule\n---\n\n# seysmicheskiy-shov\n\n## Описание\n\n"
           "Деформационные швы должны быть армированы и герметизированы.\n")
PLITA_MD = ("---\nbook: demo\n---\n\n# Глава\n\n## Подбор арматуры\n\n"
            "Подбор арматуры для плиты перекрытия выполняют по СП 63.13330.2018. "
            "Арматура плиты назначается по расчёту на прочность.\n")
INDEX_MD = "# INDEX — карта памяти агента\n\n## Где что лежит\n- rules/ — правила\n"


class RuntimeToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "knowledge"
        (self.root / "rules").mkdir(parents=True)
        (self.root / "books" / "demo").mkdir(parents=True)
        (self.root / "INDEX.md").write_text(INDEX_MD, encoding="utf-8")
        (self.root / "rules" / "sp-20-13330.md").write_text(SP20_MD, encoding="utf-8")
        (self.root / "rules" / "seysmicheskiy-shov.md").write_text(SHOV_MD, encoding="utf-8")
        (self.root / "books" / "demo" / "plita.md").write_text(PLITA_MD, encoding="utf-8")

        self.db = base / "index.db"
        self.fake_emb = FakeEmbeddingClient(dim=1536)
        with SQLiteVecStore(self.db) as store:
            self.summary = reindex_all(store, self.fake_emb, self.root)

        # временная crm.db с users/events (для аудита)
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

        self._orig_key = os.environ.pop("OPENAI_API_KEY", None)

    def tearDown(self) -> None:
        if self._orig_key is not None:
            os.environ["OPENAI_API_KEY"] = self._orig_key
        self.tmp.cleanup()

    def _cfg(self) -> dict:
        return {
            "crm": {"db_path": str(self.crm_db)},
            "knowledge": {"root": str(self.root)},
            "index": {"db_path": str(self.db)},
            "limits": {"max_tool_calls_per_task": 8, "max_tokens_per_task": 40000,
                       "max_cost_per_day_usd": 5.0},
            "model_learning": "gpt-4o-mini", "model_work": "gpt-4o",
            "escalation": {"max_tool_calls_without_result": 3},
            "pricing_usd_per_1m": {},
        }

    def _events(self) -> list[str]:
        con = sqlite3.connect(str(self.crm_db))
        try:
            return [r[0] for r in con.execute("SELECT body FROM events ORDER BY id")]
        finally:
            con.close()

    # --- схемы и промпты ------------------------------------------------------
    def test_schemas_and_prompts(self) -> None:
        for schema_list in (tools.LEARNING_TOOLS, tools.WORK_TOOLS):
            names = [t["function"]["name"] for t in schema_list]
            self.assertIn("search_knowledge", names)
            self.assertIn("read_knowledge", names)
        search = tools.SEARCH_KNOWLEDGE_TOOL["function"]
        self.assertEqual(search["name"], "search_knowledge")
        self.assertEqual(search["parameters"]["required"], ["query"])
        self.assertIn("k", search["parameters"]["properties"])
        read = tools.READ_KNOWLEDGE_TOOL["function"]
        self.assertEqual(read["name"], "read_knowledge")
        self.assertEqual(read["parameters"]["required"], ["path"])
        for prompt in (context_builder.SYSTEM_LEARNING, context_builder.SYSTEM_WORK,
                       context_builder.SYSTEM_EXECUTION):
            self.assertIn("search_knowledge", prompt)
            self.assertIn("read_knowledge", prompt)
            # правила честности: не врать, объяснять причину отказа
            self.assertIn("НИКОГДА не выдумывай", prompt)
            self.assertIn("Удаление файлов и блоков знаний", prompt)
            self.assertIn("объясни причину", prompt)

    def test_finalize_ingestion_protects_existing_content(self) -> None:
        chapters = [{"title": "Глава 1. Защита", "start": 1, "end": 5}]
        fname = tools._chapter_file_text("guard-book", 1, chapters[0])[0]
        target = Path(self.root) / "books" / "guard-book" / fname
        # новый файл создаётся шаблоном
        res = tools.finalize_ingestion(self.root, "guard-book", chapters, confirm=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(target.exists())
        # шаблон без содержания перезаписать можно
        res2 = tools.finalize_ingestion(self.root, "guard-book", chapters, confirm=True)
        self.assertTrue(res2["ok"], res2)
        # появился реальный материал — перезапись запрещена
        real = target.read_text(encoding="utf-8").replace(
            "## Описание\n", "## Описание\n\nВажный текст главы.\n")
        target.write_text(real, encoding="utf-8")
        res3 = tools.finalize_ingestion(self.root, "guard-book", chapters, confirm=True)
        self.assertFalse(res3["ok"])
        self.assertIn("защищены от перезаписи", res3["error"])
        self.assertIn("владелец/архитектор", res3["error"])
        self.assertIn("Важный текст главы.", target.read_text(encoding="utf-8"))

    # --- search_knowledge: гибрид с эмбеддингами -------------------------------
    def test_search_knowledge_hybrid(self) -> None:
        hits = tools.search_knowledge("арматуры для плиты", 3,
                                      index_db_path=self.db,
                                      embedding_client=self.fake_emb)
        self.assertTrue(hits)
        top = hits[0]
        self.assertEqual(top["path"], "books/demo/plita.md")
        self.assertEqual(top["chapter"], "Подбор арматуры")
        self.assertEqual(top["source"], "both")
        for key in ("chunk_id", "path", "chapter", "content", "score", "source"):
            self.assertIn(key, top)
        self.assertIn("арматуры", top["content"].lower())
        # точный код — через FTS
        hits2 = tools.search_knowledge("СП 20.13330", 3, index_db_path=self.db,
                                       embedding_client=self.fake_emb)
        self.assertTrue(any(h["path"] == "rules/sp-20-13330.md" for h in hits2))

    # --- search_knowledge: fallback на FTS без ключа/эмбеддингов ----------------
    def test_search_knowledge_fallback_fts_without_key(self) -> None:
        # embedding_client не передан, OPENAI_API_KEY нет → FTS-плечо
        hits = tools.search_knowledge("деформационные швы", 3, index_db_path=self.db)
        self.assertTrue(hits)
        self.assertEqual(hits[0]["path"], "rules/seysmicheskiy-shov.md")
        self.assertEqual(hits[0]["source"], "fts")

    # --- search_knowledge: нет индекса / пустой индекс -------------------------
    def test_search_knowledge_missing_or_empty_index(self) -> None:
        missing = Path(self.tmp.name) / "nope.db"
        self.assertEqual(tools.search_knowledge("арматура", 3, index_db_path=missing), [])
        self.assertFalse(missing.exists())  # поиск не создаёт index.db
        empty = Path(self.tmp.name) / "empty.db"
        with SQLiteVecStore(empty) as store:
            self.assertEqual(store.stats()["count"], 0)
        self.assertEqual(tools.search_knowledge("арматура", 3, index_db_path=empty), [])

    # --- read_knowledge: whitelist -------------------------------------------
    def test_read_knowledge_whitelist(self) -> None:
        text = tools.read_knowledge("rules/seysmicheskiy-shov.md",
                                    knowledge_root=self.root)
        self.assertIn("герметизированы", text)
        self.assertTrue(text.startswith("---"))
        # за пределы knowledge/ — нельзя
        (Path(self.tmp.name) / "secret.md").write_text("секрет", encoding="utf-8")
        for bad in ("../secret.md", "rules/../../secret.md", "/etc/passwd",
                    "..\\secret.md", "~/.ssh/id_rsa", ""):
            with self.assertRaises(ValueError, msg=bad):
                tools.read_knowledge(bad, knowledge_root=self.root)
        # не .md и несуществующий файл
        (self.root / "note.txt").write_text("txt", encoding="utf-8")
        with self.assertRaises(ValueError):
            tools.read_knowledge("note.txt", knowledge_root=self.root)
        with self.assertRaises(FileNotFoundError):
            tools.read_knowledge("rules/no-such.md", knowledge_root=self.root)

    # --- context_builder: фрагменты поиска; fallback на INDEX ------------------
    def test_context_builder_fragments_and_index_fallback(self) -> None:
        task = {"id": 1, "title": "Подбор арматуры для плиты",
                "description": "плита перекрытия", "module": "02"}
        msgs = context_builder.build_execution_messages(
            task, self.root, index_db_path=self.db)
        system = msgs[0]["content"]
        self.assertIn("Релевантные фрагменты knowledge/:", system)
        self.assertIn("books/demo/plita.md", system)
        self.assertIn("INDEX.md", system)  # сводка базы всегда есть

        # индекс отсутствует → фрагментов нет, остаётся fallback на INDEX
        msgs2 = context_builder.build_execution_messages(
            task, self.root, index_db_path=Path(self.tmp.name) / "nope.db")
        system2 = msgs2[0]["content"]
        self.assertNotIn("Релевантные фрагменты knowledge/", system2)
        self.assertIn("INDEX.md", system2)
        self.assertIn("Где что лежит", system2)

        # work и learning тоже получают фрагменты
        wmsgs = context_builder.build_work_messages(
            "что сказано про деформационные швы?", [], self.root,
            tasks=[], index_db_path=self.db)
        self.assertIn("rules/seysmicheskiy-shov.md", wmsgs[0]["content"])
        lmsgs = context_builder.build_learning_messages(
            "арматура плиты перекрытия", [], self.root, index_db_path=self.db)
        self.assertIn("books/demo/plita.md", lmsgs[0]["content"])

    # --- аудит search_knowledge в executor'ах (work/learning) ------------------
    def test_audit_event_on_search_knowledge(self) -> None:
        cfg = self._cfg()
        out = runtime_main.execute_work_tool(
            cfg, None, None, 7,
            {"name": "search_knowledge", "arguments": {"query": "деформационные швы", "k": 3}},
            [])
        self.assertTrue(out["ok"])
        self.assertGreaterEqual(out["count"], 1)
        self.assertEqual(out["items"][0]["path"], "rules/seysmicheskiy-shov.md")
        events = [e for e in self._events() if e.startswith("[agent] search_knowledge")]
        self.assertEqual(len(events), 1)
        body = events[0]
        for token in ("session=7", '"query": "деформационные швы"', '"k": 3',
                      '"returned_count":', '"duration_ms":'):
            self.assertIn(token, body)
        # learning-исполнитель — тоже пишет аудит
        out2 = runtime_main.execute_learning_tool(
            cfg, None, 8,
            {"name": "search_knowledge", "arguments": {"query": "СП 20.13330"}}, [])
        self.assertTrue(out2["ok"])
        events2 = [e for e in self._events() if e.startswith("[agent] search_knowledge")]
        self.assertEqual(len(events2), 2)
        self.assertIn("session=8", events2[1])
        # read_knowledge через executor
        rd = runtime_main.execute_learning_tool(
            cfg, None, 8,
            {"name": "read_knowledge",
             "arguments": {"path": "rules/seysmicheskiy-shov.md"}}, [])
        self.assertTrue(rd["ok"])
        self.assertIn("герметизированы", rd["content"])
        bad = runtime_main.execute_learning_tool(
            cfg, None, 8, {"name": "read_knowledge", "arguments": {"path": "../x.md"}}, [])
        self.assertFalse(bad["ok"])

    # --- сквозной mock-сценарий: агент вызывает search_knowledge в work и learning
    def test_e2e_mock_agent_calls_search_knowledge_both_profiles(self) -> None:
        class FakeCrm:
            def __init__(self, items: dict) -> None:
                self.items = items
                self.replies: list[tuple[int, str]] = []

            def pending(self, mode: str) -> list[dict]:
                return self.items.get(mode, [])

            def session_messages(self, sid: int, after: int = 0) -> list[dict]:
                return []

            def tasks(self) -> list[dict]:
                return []

            def agent_reply(self, sid: int, content: str, tool_calls=None) -> None:
                self.replies.append((sid, content))

        cfg = self._cfg()
        state = runtime_main.State(str(Path(self.tmp.name) / "state"))
        llm = LLMClient(pricing={}, mock=True)
        runtime_main._LLM_CFG = {"roles": {}, "providers": []}

        crm = FakeCrm({
            "learning": [{"session_id": 11, "content": "/search арматуры для плиты"}],
            "work": [{"session_id": 12, "content": "/search деформационные швы"}],
        })
        runtime_main._handle_mode(cfg, crm, llm, state, "learning")
        runtime_main._handle_mode(cfg, crm, llm, state, "work")

        self.assertEqual(len(crm.replies), 2)
        by_sid = dict(crm.replies)
        self.assertIn("Поиск по базе знаний выполнен", by_sid[11])
        self.assertIn("Поиск по базе знаний выполнен", by_sid[12])

        events = self._events()
        searches = [e for e in events if e.startswith("[agent] search_knowledge")]
        self.assertEqual(len(searches), 2)
        self.assertTrue(any("session=11" in e for e in searches))
        self.assertTrue(any("session=12" in e for e in searches))
        self.assertTrue(any("returned_count=0" not in e for e in searches))


if __name__ == "__main__":
    unittest.main(verbosity=2)
