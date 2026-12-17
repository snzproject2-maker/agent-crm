#!/usr/bin/env python3
"""Тесты этапа 3.6: CRM API базы знаний (поиск/статистика/файл/переиндексация).

Запуск из crm/server:  python3 test_knowledge_api.py
Используется Flask test client; сессии ролей ставятся через session_transaction
(без паролей). Переиндексация запускается реальным фоновым процессом indexer.py
против локального стаба OpenAI /v1/embeddings.

Изоляция: KB_ROOT / KB_INDEX_DB / KB_REINDEX_LOG / KB_INDEXER_CONFIG
подменяются на временный каталог (копия knowledge/ + временный index.db и
config.yaml), поэтому боевой agent-brain/index.db тестами не изменяется.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import app as crm  # noqa: E402


class _EmbStub:
    """Мини-стаб OpenAI /v1/embeddings (dim 1536) для фонового reindex."""

    def __init__(self) -> None:
        self.requests = 0

    def start(self) -> tuple[str, HTTPServer]:
        state = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"{}")
                inputs = body.get("input") or []
                if isinstance(inputs, str):
                    inputs = [inputs]
                state.requests += 1
                data = []
                for i, text in enumerate(inputs):
                    h = int.from_bytes(hashlib.sha256(str(text).encode()).digest()[:4], "big")
                    vec = [((h >> (k % 32)) & 1) + 0.001 for k in range(1536)]
                    data.append({"object": "embedding", "index": i, "embedding": vec})
                tokens = sum(len(str(x).split()) for x in inputs)
                payload = json.dumps({
                    "object": "list", "data": data, "model": body.get("model"),
                    "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{srv.server_address[1]}/v1", srv


class KnowledgeApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        con = sqlite3.connect(crm.DB_PATH)
        try:
            rows = con.execute(
                "SELECT id, role FROM users WHERE active=1 ORDER BY id").fetchall()
        finally:
            con.close()
        cls.uid = {}
        for uid, role in rows:
            cls.uid.setdefault(role, uid)
        for need in ("admin", "architect", "student"):
            if need not in cls.uid:
                raise unittest.SkipTest(f"в crm.db нет активного пользователя роли {need}")
        cls._isolate_knowledge_paths()

    @classmethod
    def _isolate_knowledge_paths(cls) -> None:
        """Увести пути базы знаний/индекса во временный каталог (боевой не трогаем)."""
        cls._prod_kb = {
            "KB_ROOT": crm.KB_ROOT,
            "KB_INDEX_DB": crm.KB_INDEX_DB,
            "KB_REINDEX_LOG": crm.KB_REINDEX_LOG,
            "KB_INDEXER_CONFIG": getattr(crm, "KB_INDEXER_CONFIG", None),
        }
        cls.tmp = Path(tempfile.mkdtemp(prefix="kb_api_test_"))
        cls.addClassCleanup(shutil.rmtree, str(cls.tmp), ignore_errors=True)
        for attr, val in cls._prod_kb.items():
            cls.addClassCleanup(setattr, crm, attr, val)

        tmp_kb = cls.tmp / "knowledge"
        shutil.copytree(cls._prod_kb["KB_ROOT"], tmp_kb)
        tmp_brain = cls.tmp / "agent-brain"
        tmp_brain.mkdir(parents=True, exist_ok=True)
        tmp_index = tmp_brain / "index.db"
        cfg_path = cls.tmp / "config.yaml"
        cfg = {
            "knowledge": {"root": str(tmp_kb)},
            "index": {"db_path": str(tmp_index)},
            "morphology": {"stemmer": "russian"},
            "embeddings": {"model": "text-embedding-3-small", "dim": 1536,
                           "env_key": "OPENAI_API_KEY", "cost_per_1m_usd": 0.02},
            "crm": {"db_path": str(cls.tmp / "no-crm.db")},
        }
        cfg_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        crm.KB_ROOT = str(tmp_kb)
        crm.KB_INDEX_DB = str(tmp_index)
        crm.KB_REINDEX_LOG = str(tmp_brain / "reindex.log")
        crm.KB_INDEXER_CONFIG = str(cfg_path)

        # начальный временный индекс собираем через стаб эмбеддингов
        stub = _EmbStub()
        base_url, srv = stub.start()
        env = os.environ.copy()
        env["OPENAI_API_KEY"] = "sk-stub"
        env["OPENAI_BASE_URL"] = base_url
        try:
            proc = subprocess.run(
                [sys.executable, str(Path(crm.RUNTIME_DIR) / "indexer.py"),
                 "--reindex", "--config", str(cfg_path)],
                cwd=crm.RUNTIME_DIR, env=env, capture_output=True,
                text=True, timeout=90)
        finally:
            srv.shutdown()
            srv.server_close()
        if proc.returncode != 0:
            raise RuntimeError(
                "не удалось собрать временный индекс: "
                + (proc.stdout + proc.stderr)[-1000:])

    def _client_for(self, role: str):
        client = crm.app.test_client()
        with client.session_transaction() as sess:
            sess["uid"] = self.uid[role]
        return client

    # 1. Поиск: доступен всем ролям; ACL соблюдается
    def test_01_search_all_roles(self) -> None:
        orig_key = os.environ.pop("OPENAI_API_KEY", None)
        try:
            for role in ("admin", "architect", "student"):
                client = self._client_for(role)
                r = client.post("/api/knowledge/search",
                                json={"query": "деформационные швы", "k": 3})
                self.assertEqual(r.status_code, 200, role)
                j = r.get_json()
                self.assertGreaterEqual(j["count"], 1)
                top = j["results"][0]
                self.assertEqual(top["path"], "rules/seysmicheskiy-shov.md")
                for key in ("chunk_id", "path", "chapter", "content", "score", "source"):
                    self.assertIn(key, top)
            # пустой запрос → 400
            r = self._client_for("student").post("/api/knowledge/search", json={"query": "  "})
            self.assertEqual(r.status_code, 400)
            # без входа → 401
            r = crm.app.test_client().post("/api/knowledge/search", json={"query": "x"})
            self.assertEqual(r.status_code, 401)
        finally:
            if orig_key is not None:
                os.environ["OPENAI_API_KEY"] = orig_key

    # 2. Статистика индекса доступна всем ролям
    def test_02_stats(self) -> None:
        r = self._client_for("student").get("/api/knowledge/stats")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        s = j["stats"]
        self.assertTrue(s["exists"])
        self.assertGreater(s["count"], 0)
        self.assertEqual(s["model"], "text-embedding-3-small")
        self.assertEqual(s["dim"], 1536)
        self.assertEqual(s["stemmer"], "russian")
        self.assertTrue(s["last_indexed"])
        self.assertGreater(s["size_mb"], 0)
        self.assertIn("reindex", j)
        self.assertEqual(crm.app.test_client().get("/api/knowledge/stats").status_code, 401)

    # 3. Переиндексация: только admin; фоновый процесс; статус виден в stats
    def test_03_reindex_admin_only_and_success(self) -> None:
        for role in ("student", "architect"):
            r = self._client_for(role).post("/api/knowledge/reindex")
            self.assertEqual(r.status_code, 403, role)

        stub = _EmbStub()
        base_url, srv = stub.start()
        old_key = os.environ.get("OPENAI_API_KEY")
        old_base = os.environ.get("OPENAI_BASE_URL")
        os.environ["OPENAI_API_KEY"] = "sk-stub"
        os.environ["OPENAI_BASE_URL"] = base_url
        try:
            admin = self._client_for("admin")
            r = admin.post("/api/knowledge/reindex")
            self.assertIn(r.status_code, (200, 202))
            j = r.get_json()
            self.assertIn("job_id", j)
            self.assertEqual(j["status"], "running")

            # ждём завершения через /api/knowledge/stats
            job = None
            deadline = time.time() + 90
            while time.time() < deadline:
                st = admin.get("/api/knowledge/stats").get_json()
                job = st.get("reindex")
                if job and job["job_id"] == j["job_id"] and job["status"] != "running":
                    break
                time.sleep(0.5)
            self.assertIsNotNone(job)
            self.assertEqual(job["status"], "done", job)
            self.assertIsNotNone(job["summary"])
            self.assertEqual(job["summary"]["files"], 7)      # все .md кроме INDEX.md
            self.assertGreater(job["summary"]["chunks"], 0)
            self.assertGreater(job["summary"]["tokens"], 0)
            self.assertGreaterEqual(stub.requests, 1)          # эмбеддинги реально звались
            after = crm._kb_read_stats()
            self.assertEqual(after["count"], job["summary"]["chunks"])
            self.assertTrue(after["last_indexed"])
        finally:
            srv.shutdown()
            srv.server_close()
            if old_key is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old_key
            if old_base is None:
                os.environ.pop("OPENAI_BASE_URL", None)
            else:
                os.environ["OPENAI_BASE_URL"] = old_base

    # 4. Просмотр файла knowledge/ по клику + whitelist
    def test_04_file_view_and_whitelist(self) -> None:
        c = self._client_for("student")
        r = c.get("/api/knowledge/file?path=rules/seysmicheskiy-shov.md")
        self.assertEqual(r.status_code, 200)
        j = r.get_json()
        self.assertEqual(j["path"], "rules/seysmicheskiy-shov.md")
        self.assertIn("герметизированы", j["content"])
        # traversal / абсолютный путь → 400
        self.assertEqual(c.get("/api/knowledge/file?path=../crm/server/app.py").status_code, 400)
        self.assertEqual(c.get("/api/knowledge/file?path=/etc/passwd").status_code, 400)
        # нет файла → 404
        self.assertEqual(c.get("/api/knowledge/file?path=rules/no-such.md").status_code, 404)

    # 5. Статистика при отсутствии индекса — нули, без ошибки
    def test_05_stats_missing_index(self) -> None:
        old = crm.KB_INDEX_DB
        crm.KB_INDEX_DB = str(HERE / "no-such-index.db")
        try:
            s = crm._kb_read_stats()
            self.assertFalse(s["exists"])
            self.assertEqual(s["count"], 0)
            h = crm._kb_health()
            self.assertEqual(h["chunks"], 0)
            self.assertFalse(h["fts_ok"])
            self.assertFalse(h["vec_ok"])
            self.assertTrue(h["stale"])
            self.assertFalse(h["ok"])
            self.assertEqual(h["status"], "empty")
        finally:
            crm.KB_INDEX_DB = old

    # 6. UI: страница «База знаний» присутствует в SPA
    def test_06_ui_knowledge_page_present(self) -> None:
        html = (HERE / "index.html").read_text(encoding="utf-8")
        for needle in ('data-s="knowledge"', "scr-knowledge", "kbSearch", "kbReindex",
                       "/knowledge/search", "/knowledge/stats", "/knowledge/reindex",
                       "/knowledge/file", "loadKnowledge", "kbWarning",
                       "Индекс пуст, поиск не работает"):
            self.assertIn(needle, html)
        r = self._client_for("student").get("/")
        self.assertEqual(r.status_code, 200)

    # 7. Health-проверка индекса: /api/health + health в /api/knowledge/stats
    def test_07_health_endpoint(self) -> None:
        r = crm.app.test_client().get("/api/health")
        self.assertEqual(r.status_code, 200)
        h = r.get_json()
        for key in ("chunks", "fts_ok", "vec_ok", "last_indexed", "stale"):
            self.assertIn(key, h)
        self.assertGreater(h["chunks"], 0)
        self.assertEqual(h["fts_count"], h["chunks"])
        self.assertTrue(h["fts_ok"])
        self.assertTrue(h["vec_ok"])       # временный индекс собран со стаб-эмбеддингами
        self.assertFalse(h["stale"])
        self.assertTrue(h["ok"])
        self.assertEqual(h["status"], "ok")
        # health включён и в /api/knowledge/stats (используется UI)
        st = self._client_for("student").get("/api/knowledge/stats").get_json()
        self.assertIn("health", st)
        self.assertEqual(st["health"]["chunks"], h["chunks"])
        # stale при превышении порога свежести
        old_hours = crm.KB_STALE_HOURS
        crm.KB_STALE_HOURS = -1
        try:
            h2 = crm._kb_health()
        finally:
            crm.KB_STALE_HOURS = old_hours
        self.assertTrue(h2["stale"])
        self.assertFalse(h2["ok"])
        self.assertEqual(h2["status"], "degraded")

    # 8. Админский блок «Здоровье системы»: /api/admin/health (только admin) + UI
    def test_08_admin_health_panel(self) -> None:
        self.assertEqual(crm.app.test_client().get("/api/admin/health").status_code, 401)
        for role in ("student", "architect"):
            r = self._client_for(role).get("/api/admin/health")
            self.assertEqual(r.status_code, 403, role)
        r = self._client_for("admin").get("/api/admin/health")
        self.assertEqual(r.status_code, 200)
        h = r.get_json()
        for key in ("checked_at", "overall", "alerts", "crm", "index",
                    "agent", "queue", "problems"):
            self.assertIn(key, h)
        self.assertIn(h["overall"], ("ok", "warn", "error"))
        self.assertIsInstance(h["alerts"], list)
        # индекс берётся из временного KB_INDEX_DB (собран в setUpClass)
        self.assertEqual(h["index"]["chunks"], 8)
        self.assertTrue(h["index"]["vec_ok"])
        self.assertTrue(h["crm"]["ok"])
        for key in ("online", "last_poll_age_sec", "pending", "stalled_count"):
            self.assertIn(key, h["agent"])
        self.assertIn("items", h["queue"])
        self.assertIn("counts", h["problems"])
        # UI: пункт меню и экран здоровья присутствуют в SPA
        html = (HERE / "index.html").read_text(encoding="utf-8")
        for needle in ('data-s="health"', "scr-health", "loadHealth",
                       "/admin/health", "Здоровье системы"):
            self.assertIn(needle, html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
