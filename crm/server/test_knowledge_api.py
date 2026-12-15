#!/usr/bin/env python3
"""Тесты этапа 3.6: CRM API базы знаний (поиск/статистика/файл/переиндексация).

Запуск из crm/server:  python3 test_knowledge_api.py
Используется Flask test client; сессии ролей ставятся через session_transaction
(без паролей). Переиндексация запускается реальным фоновым процессом indexer.py
против локального стаба OpenAI /v1/embeddings.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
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
        finally:
            crm.KB_INDEX_DB = old

    # 6. UI: страница «База знаний» присутствует в SPA
    def test_06_ui_knowledge_page_present(self) -> None:
        html = (HERE / "index.html").read_text(encoding="utf-8")
        for needle in ('data-s="knowledge"', "scr-knowledge", "kbSearch", "kbReindex",
                       "/knowledge/search", "/knowledge/stats", "/knowledge/reindex",
                       "/knowledge/file", "loadKnowledge"):
            self.assertIn(needle, html)
        r = self._client_for("student").get("/")
        self.assertEqual(r.status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
