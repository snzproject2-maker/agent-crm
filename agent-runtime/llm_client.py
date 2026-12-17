"""LLM-клиент рантайма: OpenAI + Anthropic по HTTP, ретраи 3x на 429/5xx, таймаут 60с.

Без внешних SDK: используется requests (stdlib-совместимо).
Ключи берутся из ENV: OPENAI_API_KEY, ANTHROPIC_API_KEY.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field

import requests


class LLMError(Exception):
    pass


@dataclass
class LLMResult:
    content: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    model: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0


def _message_text(content) -> str:
    """Текст из content (строка или multimodal-массив частей OpenAI)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = [str(p.get("text") or "") for p in content
                 if isinstance(p, dict) and p.get("type") == "text"]
        return "\n".join(t for t in texts if t)
    return str(content or "")


def _anthropic_content(content):
    """Привести content (строка / OpenAI multimodal) к формату Anthropic."""
    if isinstance(content, str) or content is None:
        return content or ""
    if not isinstance(content, list):
        return str(content)
    blocks: list[dict] = []
    for part in content:
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text":
            blocks.append({"type": "text", "text": str(part.get("text") or "")})
        elif part.get("type") == "image_url":
            url = str((part.get("image_url") or {}).get("url") or "")
            m = re.match(r"data:([^;]+);base64,(.+)", url, re.S)
            if m:
                blocks.append({"type": "image", "source": {
                    "type": "base64", "media_type": m.group(1), "data": m.group(2)}})
    return blocks or ""


def _flatten_for_text_only(messages: list[dict]) -> list[dict]:
    """Для provider'ов без vision: multimodal content → обычный текст."""
    out: list[dict] = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, list):
            m = dict(m)
            m["content"] = _message_text(c)
        out.append(m)
    return out


class LLMClient:
    TIMEOUT = 60
    MAX_RETRIES = 3

    def __init__(self, pricing: dict | None = None, mock: bool = False):
        self.pricing = pricing or {}
        self.mock = mock

    # --- стоимость ---------------------------------------------------------
    def cost(self, model: str, tokens_in: int, tokens_out: int) -> float:
        p = self.pricing.get(model, {})
        return (tokens_in / 1_000_000 * float(p.get("in", 0.0))
                + tokens_out / 1_000_000 * float(p.get("out", 0.0)))

    # --- вход --------------------------------------------------------------
    def chat(self, messages: list[dict], tools: list[dict] | None = None,
             model: str = "gpt-4o-mini", *,
             provider: str | None = None,
             base_url: str | None = None,
             env_key: str | None = None) -> LLMResult:
        if self.mock:
            return self._mock_chat(messages, tools, model)
        if provider == "openai_compatible":
            return self._openai_compatible(messages, tools, model,
                                           base_url=base_url, env_key=env_key)
        if provider == "anthropic":
            return self._anthropic(messages, tools, model)
        if provider == "openai":
            return self._openai(messages, tools, model)
        if provider is not None:
            raise LLMError(f"неизвестный провайдер: {provider!r} "
                           f"(допустимо: openai | anthropic | openai_compatible)")
        if model.startswith("claude"):
            return self._anthropic(messages, tools, model)
        return self._openai(messages, tools, model)

    # --- escalation (этап 2.3) ---------------------------------------------
    def escalate(self, messages: list[dict], model: str, *,
                 provider: str | None = None,
                 base_url: str | None = None,
                 env_key: str | None = None) -> LLMResult:
        """Вызов escalation-модели (o1 / claude / deepseek-reasoner) без инструментов —
        углублённый ответ по уже собранному контексту."""
        return self.chat(messages, tools=None, model=model,
                         provider=provider, base_url=base_url, env_key=env_key)

    # --- HTTP с ретраями ---------------------------------------------------
    def _post(self, url: str, headers: dict, body: dict) -> dict:
        last: Exception | str = ""
        for attempt in range(1, self.MAX_RETRIES + 1):
            try:
                r = requests.post(url, headers=headers, json=body, timeout=self.TIMEOUT)
            except requests.RequestException as e:
                last = e
                time.sleep(attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                last = f"HTTP {r.status_code}"
                time.sleep(attempt)
                continue
            if r.status_code >= 400:
                raise LLMError(f"HTTP {r.status_code}: {r.text[:300]}")
            return r.json()
        raise LLMError(f"LLM недоступен после {self.MAX_RETRIES} попыток: {last}")

    # --- OpenAI ------------------------------------------------------------
    def _openai(self, messages, tools, model) -> LLMResult:
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if not key:
            raise LLMError("OPENAI_API_KEY не задан в ENV")
        base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
        body: dict = {"model": model, "messages": messages}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        data = self._post(base + "/chat/completions",
                          {"Authorization": "Bearer " + key,
                           "Content-Type": "application/json"}, body)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError("неожиданный ответ OpenAI: " + str(data)[:200])
        tool_calls: list[dict] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw)
            except Exception:
                args = {"_raw": raw}
            tool_calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""),
                               "arguments": args})
        usage = data.get("usage") or {}
        tin = int(usage.get("prompt_tokens", 0))
        tout = int(usage.get("completion_tokens", 0))
        return LLMResult(msg.get("content") or "", tool_calls, model, tin, tout,
                         self.cost(model, tin, tout))

    # --- openai_compatible (DeepSeek и др.; этап A) -------------------------
    def _resolve_env_key(self, model: str, provider_name: str, env_key: str | None) -> str:
        """Имя ENV-переменной с ключом: явный env_key -> соглашение по провайдеру/модели."""
        if env_key:
            return env_key.strip()
        if provider_name == "deepseek" or model.startswith("deepseek"):
            return "DEEPSEEK_API_KEY"
        if provider_name == "openai" or model.startswith(("gpt", "o1")):
            return "OPENAI_API_KEY"
        if provider_name == "anthropic" or model.startswith("claude"):
            return "ANTHROPIC_API_KEY"
        raise LLMError("openai_compatible: не задан env_key (имя ENV-переменной с ключом)")

    def _openai_compatible(self, messages, tools, model, *,
                           base_url: str | None = None,
                           env_key: str | None = None) -> LLMResult:
        """OpenAI-совместимый провайдер (DeepSeek и т.п.):
        POST {base_url}/chat/completions, ключ из ENV (env_key/соглашение)."""
        if not base_url:
            raise LLMError("openai_compatible: не задан base_url провайдера")
        provider_name = "deepseek" if model.startswith("deepseek") else ""
        env_var = self._resolve_env_key(model, provider_name, env_key)
        key = os.environ.get(env_var, "").strip()
        if not key:
            raise LLMError(f"{env_var} не задан в ENV")
        url = base_url.rstrip("/") + "/chat/completions"
        body_msgs = _flatten_for_text_only(messages) if model.startswith("deepseek") else messages
        body: dict = {"model": model, "messages": body_msgs, "max_tokens": 2048}
        if tools:
            body["tools"] = tools
            body["tool_choice"] = "auto"
        data = self._post(url,
                          {"Authorization": "Bearer " + key,
                           "Content-Type": "application/json"}, body)
        try:
            msg = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError):
            raise LLMError("неожиданный ответ openai_compatible: " + str(data)[:200])
        tool_calls: list[dict] = []
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            raw = fn.get("arguments") or "{}"
            try:
                args = json.loads(raw)
            except Exception:
                args = {"_raw": raw}
            tool_calls.append({"id": tc.get("id", ""), "name": fn.get("name", ""),
                               "arguments": args})
        usage = data.get("usage") or {}
        tin = int(usage.get("prompt_tokens", 0))
        tout = int(usage.get("completion_tokens", 0))
        return LLMResult(msg.get("content") or "", tool_calls, model, tin, tout,
                         self.cost(model, tin, tout))

    # --- Anthropic ---------------------------------------------------------
    def _anthropic(self, messages, tools, model) -> LLMResult:
        key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not key:
            raise LLMError("ANTHROPIC_API_KEY не задан в ENV")
        base = os.environ.get("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1").rstrip("/")
        system = "\n".join(_message_text(m.get("content", ""))
                           for m in messages if m.get("role") == "system")
        msgs = [{"role": m["role"], "content": _anthropic_content(m.get("content", ""))}
                for m in messages if m.get("role") in ("user", "assistant")]
        body: dict = {"model": model, "max_tokens": 1024, "system": system, "messages": msgs}
        if tools:
            body["tools"] = [{
                "name": t["function"]["name"],
                "description": t["function"].get("description", ""),
                "input_schema": t["function"].get("parameters",
                                                  {"type": "object", "properties": {}}),
            } for t in tools]
        data = self._post(base + "/messages",
                          {"x-api-key": key, "anthropic-version": "2023-06-01",
                           "Content-Type": "application/json"}, body)
        texts: list[str] = []
        tool_calls: list[dict] = []
        for block in data.get("content", []):
            if block.get("type") == "text":
                texts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                tool_calls.append({"id": block.get("id", ""), "name": block.get("name", ""),
                                   "arguments": block.get("input") or {}})
        usage = data.get("usage") or {}
        tin = int(usage.get("input_tokens", 0))
        tout = int(usage.get("output_tokens", 0))
        return LLMResult("\n".join(texts), tool_calls, model, tin, tout,
                         self.cost(model, tin, tout))

    # --- mock (разработка без API-ключей) ----------------------------------
    def _mock_chat(self, messages, tools, model) -> LLMResult:
        last_user = _message_text(next((m.get("content", "") for m in reversed(messages)
                                        if m.get("role") == "user"), ""))
        has_tool_result = any(m.get("role") == "tool" for m in messages)
        search_done = any(m.get("role") == "tool"
                          and "mock_search" in str(m.get("tool_call_id") or "")
                          for m in messages)
        tin = sum(len(_message_text(m.get("content"))) for m in messages) // 4
        low = last_user.lower()
        if model.startswith(("o1", "claude")):
            content = (f"Эскалация ({model}, mock): углублённый ответ на "
                       f"«{last_user[:90]}».")
            tout = len(content) // 4
            return LLMResult(content, [], model, tin, tout, self.cost(model, tin, tout))
        if "/unsure" in low:
            content = "Не уверен в ответе — нужна эскалация."
            tout = len(content) // 4
            return LLMResult(content, [], model, tin, tout, self.cost(model, tin, tout))
        if not has_tool_result and tools and "/search" in low:
            # этап 3.5: поиск по базе знаний (mock)
            m = re.search(r"/search\s+(.+)", last_user, re.S)
            query = (m.group(1) if m else last_user).strip()
            args = {"query": query[:300], "k": 5}
            text = f"Ищу в базе знаний: {query[:80]}"
            tout = len(text) // 4
            return LLMResult(text, [{"id": "call_mock_search_1", "name": "search_knowledge",
                                     "arguments": args}], model, tin, tout,
                             self.cost(model, tin, tout))
        if not has_tool_result and tools and model != "gpt-4o-mini":
            m_exec = re.search(r"Выполни задачу #(\d+)", last_user)
            if m_exec:
                tid = int(m_exec.group(1))
                args = {"task_id": tid, "reason": "Задача выполнена (mock)"}
                text = "Задача выполнена, передаю на проверку."
                tout = len(text) // 4
                return LLMResult(text, [{"id": "call_mock_exec_1", "name": "request_review",
                                         "arguments": args}], model, tin, tout,
                                 self.cost(model, tin, tout))
            return self._mock_work(last_user, low, model, tin, tools)
        if not has_tool_result and tools and any(k in low for k in
                                                 ("книг", "глав", "ingest", "загруз")):
            text = "Готовлю разметку книги — проверьте черновик справа и подтвердите."
            m = re.search(r"/ingest\s+([a-z0-9-]+)", low)
            slug = m.group(1) if m else "demo-kniga"
            args = {"book_slug": slug, "chapters": [
                {"title": "Глава 1. Введение", "start": 1, "end": 10},
                {"title": "Глава 2. Основы расчёта", "start": 11, "end": 25}]}
            tout = len(text) // 4
            return LLMResult(text, [{"id": "call_mock_1", "name": "propose_ingestion",
                                     "arguments": args}], model, tin, tout,
                             self.cost(model, tin, tout))
        if has_tool_result:
            if model != "gpt-4o-mini":
                content = ("Поиск по базе знаний выполнен (mock)." if search_done
                           else "Готово (mock): действие выполнено.")
                tout = len(content) // 4
                return LLMResult(content, [], model, tin, tout, self.cost(model, tin, tout))
        if search_done:
            content = "Поиск по базе знаний выполнен (mock)."
        elif has_tool_result:
            content = ("Разметка подготовлена и показана пользователю. Запись выполняется "
                       "после подтверждения черновика в интерфейсе.")
        else:
            content = (f"Заглушка LLM (mock): получено «{last_user[:120]}». "
                       f"Для загрузки книги напишите: загрузи книгу /ingest <slug>.")
        tout = len(content) // 4
        return LLMResult(content, [], model, tin, tout, self.cost(model, tin, tout))

    # --- mock для профиля work (gpt-4o) ------------------------------------
    def _mock_work(self, last_user: str, low: str, model: str, tin: int,
                   tools: list[dict]) -> LLMResult:
        m = re.search(r"/review\s+(\d+)", low)
        if m:
            args = {"task_id": int(m.group(1)), "reason": "Готово к проверке (mock)"}
            text = "Перевожу задачу на проверку."
            tout = len(text) // 4
            return LLMResult(text, [{"id": "call_mock_work_1", "name": "request_review",
                                     "arguments": args}], model, tin, tout,
                             self.cost(model, tin, tout))
        m = re.search(r"/update\s+(\d+)\s+(in_progress|review)", low)
        if m:
            args = {"task_id": int(m.group(1)), "status": m.group(2),
                    "comment": "Статус обновлён агентом (mock)"}
            text = f"Обновляю задачу #{m.group(1)} → {m.group(2)}."
            tout = len(text) // 4
            return LLMResult(text, [{"id": "call_mock_work_2", "name": "update_task",
                                     "arguments": args}], model, tin, tout,
                             self.cost(model, tin, tout))
        if any(k in low for k in ("правил", "принцип", "запиши", "/rule", "/principle")):
            t = "principle" if "принцип" in low else "rule"
            ms = re.search(r"/(?:rule|principle)\s+([a-z0-9-]+)", low)
            slug = ms.group(1) if ms else "pravilo-iz-dialoga"
            args = {"files": [{"type": t, "slug": slug,
                               "content": last_user[:500]}]}
            text = "Подготовил файл знаний — проверьте черновик справа и подтвердите."
            tout = len(text) // 4
            return LLMResult(text, [{"id": "call_mock_work_3", "name": "propose_knowledge",
                                     "arguments": args}], model, tin, tout,
                             self.cost(model, tin, tout))
        content = (f"Заглушка LLM (work, mock): получено «{last_user[:120]}». "
                   f"Примеры: «запиши правило /rule <slug> …», /update <id> review, /review <id>.")
        tout = len(content) // 4
        return LLMResult(content, [], model, tin, tout, self.cost(model, tin, tout))
