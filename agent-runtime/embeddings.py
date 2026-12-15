"""Клиент эмбеддингов OpenAI (text-embedding-3-small, 1536 dim) для векторного слоя.

Без SDK: HTTP через requests. Батчинг до 100 текстов за вызов, ретраи
(до 3 попыток на 429/5xx и сетевые ошибки), таймаут 30 с.
Ключ — из ENV (по умолчанию OPENAI_API_KEY), в БД не хранится.
"""
from __future__ import annotations

import os
import time
from dataclasses import dataclass

import requests

DEFAULT_MODEL = "text-embedding-3-small"
DEFAULT_DIM = 1536
DEFAULT_BASE_URL = "https://api.openai.com/v1"
DEFAULT_COST_PER_1M_USD = 0.02  # text-embedding-3-small: $0.02 / 1M токенов


class EmbeddingError(RuntimeError):
    """Ошибка клиента эмбеддингов (нет ключа, HTTP-ошибка, плохой ответ)."""


@dataclass
class EmbeddingUsage:
    """Учёт расхода эмбеддингов за последний вызов embed()."""

    tokens: int = 0
    model: str = ""
    cost_usd: float = 0.0

    def as_dict(self) -> dict:
        return {"tokens": self.tokens, "model": self.model, "cost_usd": self.cost_usd}


class EmbeddingClient:
    """Клиент OpenAI /embeddings (text-embedding-3-small)."""

    BATCH_SIZE = 100   # максимум текстов на один HTTP-вызов
    MAX_RETRIES = 3    # попыток на 429/5xx/сетевые ошибки
    TIMEOUT = 30       # секунд

    def __init__(self, model: str = DEFAULT_MODEL, dim: int = DEFAULT_DIM, *,
                 api_key_env: str = "OPENAI_API_KEY",
                 base_url: str | None = None,
                 timeout: int | None = None,
                 cost_per_1m_usd: float = DEFAULT_COST_PER_1M_USD,
                 session: requests.Session | None = None) -> None:
        self.model = model
        self.dim = int(dim)
        self.api_key_env = api_key_env
        self.base_url = (base_url or os.environ.get("OPENAI_BASE_URL")
                         or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = int(timeout or self.TIMEOUT)
        self.cost_per_1m_usd = float(cost_per_1m_usd)
        self.session = session or requests.Session()
        self.last_usage: EmbeddingUsage = EmbeddingUsage(model=model)
        self.total_tokens: int = 0

    @classmethod
    def from_config(cls, cfg: dict) -> "EmbeddingClient":
        """Собрать клиент из секции config.yaml (``embeddings:``)."""
        emb = (cfg or {}).get("embeddings") or {}
        return cls(
            model=emb.get("model", DEFAULT_MODEL),
            dim=int(emb.get("dim", DEFAULT_DIM)),
            api_key_env=emb.get("env_key", "OPENAI_API_KEY"),
            cost_per_1m_usd=float(emb.get("cost_per_1m_usd", DEFAULT_COST_PER_1M_USD)),
        )

    # --- основной метод -------------------------------------------------------
    def embed(self, texts: list[str]) -> list[list[float]]:
        """Вернуть эмбеддинги для списка текстов (батчами до BATCH_SIZE).

        Результат: ``list[list[float]]`` той же длины, что ``texts``.
        Учёт токенов/модели/стоимости — в ``self.last_usage`` (EmbeddingUsage)
        и в накопительном ``self.total_tokens``.
        """
        if not texts:
            self.last_usage = EmbeddingUsage(model=self.model)
            return []

        vectors: list[list[float]] = []
        total_tokens = 0
        model = self.model

        for start in range(0, len(texts), self.BATCH_SIZE):
            batch = texts[start:start + self.BATCH_SIZE]
            data = self._post_embeddings(batch)
            try:
                items = sorted(data["data"], key=lambda d: int(d["index"]))
            except (KeyError, TypeError, ValueError) as exc:
                raise EmbeddingError(
                    "неожиданный ответ OpenAI embeddings: " + str(data)[:200]) from exc
            if len(items) != len(batch):
                raise EmbeddingError(
                    f"OpenAI вернул {len(items)} векторов на батч из {len(batch)}")
            for item in items:
                emb = item.get("embedding") or []
                if len(emb) != self.dim:
                    raise EmbeddingError(
                        f"размерность эмбеддинга {len(emb)} != ожидаемой {self.dim} "
                        f"(модель {model})")
                vectors.append(emb)
            usage = data.get("usage") or {}
            total_tokens += int(usage.get("total_tokens", 0) or 0)
            model = data.get("model", model)

        cost = total_tokens / 1_000_000 * self.cost_per_1m_usd
        self.last_usage = EmbeddingUsage(tokens=total_tokens, model=model, cost_usd=cost)
        self.total_tokens += total_tokens
        return vectors

    # --- HTTP -----------------------------------------------------------------
    def _api_key(self) -> str:
        key = os.environ.get(self.api_key_env, "").strip()
        if not key:
            raise EmbeddingError(
                f"{self.api_key_env} не задан в ENV "
                f"(нужен для эмбеддингов OpenAI {self.model})")
        return key

    def _post_embeddings(self, batch: list[str]) -> dict:
        url = self.base_url + "/embeddings"
        body = {"model": self.model, "input": batch}
        headers = {"Authorization": "Bearer " + self._api_key(),
                   "Content-Type": "application/json"}
        last: Exception | str = ""
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                resp = self.session.post(url, headers=headers, json=body,
                                         timeout=self.timeout)
            except requests.RequestException as exc:
                last = exc
                if attempt < self.MAX_RETRIES:
                    time.sleep(attempt)
                continue
            if resp.status_code == 200:
                try:
                    return resp.json()
                except ValueError as exc:
                    raise EmbeddingError(
                        "OpenAI embeddings: в ответе не JSON: " + resp.text[:200]) from exc
            if resp.status_code == 429 or resp.status_code >= 500:
                last = f"HTTP {resp.status_code}: {resp.text[:200]}"
                if attempt < self.MAX_RETRIES:
                    delay = float(attempt)
                    retry_after = resp.headers.get("Retry-After")
                    if retry_after:
                        try:
                            delay = min(max(float(retry_after), 0.0), 15.0)
                        except ValueError:
                            pass
                    time.sleep(delay)
                continue
            raise EmbeddingError(
                f"OpenAI embeddings: HTTP {resp.status_code}: {resp.text[:300]}")
        raise EmbeddingError(
            f"OpenAI embeddings недоступен после {self.MAX_RETRIES} попыток: {last}")
