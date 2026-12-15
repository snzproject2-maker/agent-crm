#!/usr/bin/env python3
"""Тесты этапа 3.1: EmbeddingClient против локального стаба OpenAI /v1/embeddings.

Проверяется: батчинг (≤100), ретраи 3× на 429 с Retry-After, отсутствие
ретраев на 400, учёт usage (tokens/model/cost), ошибка без ключа.

Запуск:  python3 test_embeddings.py
"""
from __future__ import annotations

import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import embeddings as emb_mod
from embeddings import (
    DEFAULT_DIM,
    DEFAULT_MODEL,
    EmbeddingClient,
    EmbeddingError,
    EmbeddingUsage,
)


class StubState:
    def __init__(self, dim: int = 8) -> None:
        self.dim = dim
        self.requests: list[dict] = []
        self.mode = "ok"  # ok | fail429_twice | fail400
        self.fail_count = 0

    def reset(self) -> None:
        self.requests.clear()
        self.mode = "ok"
        self.fail_count = 0


class StubHandler(BaseHTTPRequestHandler):
    state: StubState  # подменяется в setUpClass

    def log_message(self, *args) -> None:  # тишина в выводе тестов
        pass

    def _send(self, code: int, payload: dict | None = None,
              headers: dict | None = None) -> None:
        data = json.dumps(payload or {}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        st = self.state
        st.requests.append({"path": self.path, "body": body,
                            "auth": self.headers.get("Authorization")})
        if self.path != "/v1/embeddings":
            self._send(404, {"error": "not found"})
            return
        if self.headers.get("Authorization") != "Bearer test-key":
            self._send(401, {"error": "unauthorized"})
            return
        if st.mode == "fail429_twice" and st.fail_count < 2:
            st.fail_count += 1
            self._send(429, {"error": "rate limit"}, {"Retry-After": "0"})
            return
        if st.mode == "fail400":
            self._send(400, {"error": "bad request"})
            return
        inputs = body.get("input") or []
        data = []
        for i, text in enumerate(inputs):
            vec = [float(i), float(len(str(text)) % 7)] + [0.0] * (st.dim - 2)
            data.append({"object": "embedding", "index": i, "embedding": vec})
        tokens = sum(len(str(x).split()) for x in inputs)
        self._send(200, {
            "object": "list",
            "data": data,
            "model": body.get("model"),
            "usage": {"prompt_tokens": tokens, "total_tokens": tokens},
        })


class EmbeddingClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.state = StubState(dim=8)
        handler = type("H", (StubHandler,), {"state": cls.state})
        cls.httpd = HTTPServer(("127.0.0.1", 0), handler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        os.environ["TEST_OPENAI_KEY"] = "test-key"
        cls._orig_sleep = emb_mod.time.sleep
        emb_mod.time.sleep = lambda _s: None  # не ждать в ретраях

    @classmethod
    def tearDownClass(cls) -> None:
        emb_mod.time.sleep = cls._orig_sleep
        cls.httpd.shutdown()
        cls.httpd.server_close()
        os.environ.pop("TEST_OPENAI_KEY", None)

    def setUp(self) -> None:
        self.state.reset()

    def _client(self, **kwargs) -> EmbeddingClient:
        params = dict(model=DEFAULT_MODEL, dim=8, api_key_env="TEST_OPENAI_KEY",
                      base_url=f"http://127.0.0.1:{self.port}/v1")
        params.update(kwargs)
        return EmbeddingClient(**params)

    def test_defaults(self) -> None:
        self.assertEqual(DEFAULT_MODEL, "text-embedding-3-small")
        self.assertEqual(DEFAULT_DIM, 1536)

    def test_embed_basic_and_usage(self) -> None:
        client = self._client()
        texts = ["книги", "арматура плиты", "ГОСТ 27751"]
        vectors = client.embed(texts)
        self.assertEqual(len(vectors), 3)
        self.assertTrue(all(len(v) == 8 for v in vectors))
        self.assertEqual(len(self.state.requests), 1)
        self.assertEqual(self.state.requests[0]["auth"], "Bearer test-key")
        self.assertEqual(self.state.requests[0]["body"]["input"], texts)
        usage = client.last_usage
        self.assertIsInstance(usage, EmbeddingUsage)
        self.assertEqual(usage.tokens, 5)  # 1 + 2 + 2 слова
        self.assertEqual(usage.model, "text-embedding-3-small")
        self.assertAlmostEqual(usage.cost_usd, 5 / 1_000_000 * 0.02, places=12)
        self.assertEqual(client.total_tokens, 5)
        self.assertEqual(usage.as_dict()["model"], "text-embedding-3-small")

    def test_batching_100(self) -> None:
        client = self._client()
        texts = [f"текст {i}" for i in range(150)]
        vectors = client.embed(texts)
        self.assertEqual(len(vectors), 150)
        self.assertEqual(len(self.state.requests), 2)
        sizes = [len(r["body"]["input"]) for r in self.state.requests]
        self.assertEqual(sizes, [100, 50])
        self.assertEqual(client.last_usage.tokens, 300)  # 150 текстов * 2 слова

    def test_retry_429_twice_then_ok(self) -> None:
        self.state.mode = "fail429_twice"
        client = self._client()
        vectors = client.embed(["один текст"])
        self.assertEqual(len(vectors), 1)
        self.assertEqual(self.state.fail_count, 2)
        self.assertEqual(len(self.state.requests), 3)  # 2 неудачи + успех
        self.assertEqual(client.last_usage.tokens, 2)

    def test_400_no_retry(self) -> None:
        self.state.mode = "fail400"
        client = self._client()
        with self.assertRaises(EmbeddingError):
            client.embed(["x"])
        self.assertEqual(len(self.state.requests), 1)

    def test_no_api_key(self) -> None:
        os.environ.pop("TEST_OPENAI_KEY", None)
        try:
            client = self._client()
            with self.assertRaises(EmbeddingError) as ctx:
                client.embed(["x"])
            self.assertIn("TEST_OPENAI_KEY", str(ctx.exception))
        finally:
            os.environ["TEST_OPENAI_KEY"] = "test-key"

    def test_empty(self) -> None:
        client = self._client()
        self.assertEqual(client.embed([]), [])
        self.assertEqual(len(self.state.requests), 0)
        self.assertEqual(client.last_usage.tokens, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
