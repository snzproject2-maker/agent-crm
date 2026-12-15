#!/usr/bin/env python3
"""Рантайм ИИ-агента «Второй мозг» — этап 2.1: профиль learning (ingestion).

Цикл: poll CRM (/api/chat/pending) → LLM (gpt-4o-mini) + tools →
ответ в чат (/api/chat/agent-reply) → ожидание подтверждения → запись
файлов в knowledge/books/<slug>/, INDEX.md, git-commit [agent].
"""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests
import yaml

import audit
import context_builder
import tools
from llm_client import LLMClient, LLMError

RUNTIME_DIR = Path(__file__).resolve().parent


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    cfg["crm"]["base_url"] = cfg["crm"]["base_url"].rstrip("/")
    cfg["crm"]["db_path"] = str((base / cfg["crm"]["db_path"]).resolve())
    cfg["knowledge"]["root"] = str((base / cfg["knowledge"]["root"]).resolve())
    cfg["runtime"]["state_dir"] = str((base / cfg["runtime"]["state_dir"]).resolve())
    return cfg


class CrmClient:
    """Минимальный клиент CRM API (cookie-сессия сервисной учётки agent)."""

    def __init__(self, base_url: str):
        self.base = base_url
        self.s = requests.Session()

    def login(self, username: str, password: str) -> None:
        r = self.s.post(self.base + "/api/login",
                        json={"username": username, "password": password}, timeout=15)
        if r.status_code != 200:
            raise RuntimeError(f"CRM login failed: {r.status_code} {r.text[:200]}")

    def pending(self, mode: str) -> list[dict]:
        r = self.s.get(self.base + "/api/chat/pending", params={"mode": mode}, timeout=15)
        r.raise_for_status()
        return r.json().get("pending", [])

    def session_messages(self, sid: int, after: int = 0) -> list[dict]:
        r = self.s.get(self.base + f"/api/chat/session-messages/{sid}",
                       params={"after": after}, timeout=15)
        r.raise_for_status()
        return r.json().get("messages", [])

    def agent_reply(self, sid: int, content: str, tool_calls: list | None = None) -> None:
        r = self.s.post(self.base + "/api/chat/agent-reply",
                        json={"session_id": sid, "content": content,
                              "tool_calls": tool_calls or []}, timeout=15)
        r.raise_for_status()


class State:
    """Состояние рантайма: черновики ingestion + дневной расход токенов."""

    def __init__(self, state_dir: str):
        self.dir = Path(state_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.drafts_path = self.dir / "drafts.json"
        self.usage_path = self.dir / "usage.json"

    def load_drafts(self) -> dict[str, Any]:
        if self.drafts_path.exists():
            try:
                return json.loads(self.drafts_path.read_text(encoding="utf-8"))
            except Exception:
                return {}
        return {}

    def save_drafts(self, drafts: dict[str, Any]) -> None:
        self.drafts_path.write_text(json.dumps(drafts, ensure_ascii=False, indent=2),
                                    encoding="utf-8")

    def load_usage(self) -> dict:
        today = date.today().isoformat()
        if self.usage_path.exists():
            try:
                u = json.loads(self.usage_path.read_text(encoding="utf-8"))
                if u.get("date") == today:
                    return u
            except Exception:
                pass
        return {"date": today, "cost_usd": 0.0, "tokens_in": 0, "tokens_out": 0}

    def add_usage(self, tokens_in: int, tokens_out: int, cost_usd: float) -> None:
        u = self.load_usage()
        u["tokens_in"] = int(u.get("tokens_in", 0)) + int(tokens_in)
        u["tokens_out"] = int(u.get("tokens_out", 0)) + int(tokens_out)
        u["cost_usd"] = round(float(u.get("cost_usd", 0.0)) + float(cost_usd), 8)
        self.usage_path.write_text(json.dumps(u, ensure_ascii=False), encoding="utf-8")


def execute_learning_tool(cfg: dict, state: State, sid: int,
                          tc: dict, draft_cards: list[dict]) -> dict:
    name = tc.get("name", "")
    args = tc.get("arguments") or {}
    kroot = cfg["knowledge"]["root"]
    if name == "list_knowledge":
        return {"items": tools.list_knowledge(kroot, type=args.get("type"),
                                              query=args.get("query"))}
    if name == "propose_ingestion":
        try:
            res = tools.propose_ingestion(args.get("book_slug", ""),
                                          args.get("chapters") or [])
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        drafts = state.load_drafts()
        drafts[res["card"]["id"]] = {"session_id": sid, "payload": res["payload"],
                                     "created": datetime.now().isoformat(timespec="seconds")}
        state.save_drafts(drafts)
        draft_cards.append(res["card"])
        return {"ok": True, "draft_id": res["card"]["id"],
                "note": "черновик показан пользователю справа; запись — после подтверждения"}
    if name == "finalize_ingestion":
        return {"ok": False, "reason": "требуется подтверждение пользователя "
                                       "(кнопка «Подтвердить» в интерфейсе)"}
    if name == "ask_clarification":
        return tools.ask_clarification(args.get("question", ""))
    return {"ok": False, "error": f"неизвестный инструмент: {name}"}


def process_pending(cfg: dict, crm: CrmClient, llm: LLMClient, state: State) -> None:
    limits = cfg["limits"]
    model = cfg["model_learning"]
    for item in crm.pending("learning"):
        sid = item["session_id"]
        usage = state.load_usage()
        if usage["cost_usd"] >= float(limits["max_cost_per_day_usd"]):
            crm.agent_reply(sid, "⚠️ Дневной лимит стоимости LLM исчерпан — попробуйте завтра.")
            audit.log_agent_event(cfg["crm"]["db_path"], "limit_exceeded",
                                  session_id=sid,
                                  payload={"limit": limits["max_cost_per_day_usd"]})
            continue

        history = crm.session_messages(sid, after=0)
        messages = context_builder.build_learning_messages(
            item["content"], history, cfg["knowledge"]["root"])
        llm_messages: list[dict] = list(messages)

        total_in = total_out = 0
        total_cost = 0.0
        tool_count = 0
        draft_cards: list[dict] = []
        final_text = ""
        try:
            for _step in range(6):
                res = llm.chat(llm_messages, tools=tools.LEARNING_TOOLS, model=model)
                total_in += res.tokens_in
                total_out += res.tokens_out
                total_cost += res.cost_usd
                if res.content:
                    final_text = res.content
                if not res.tool_calls:
                    break
                if tool_count + len(res.tool_calls) > int(limits["max_tool_calls_per_task"]):
                    final_text = "⚠️ Достигнут лимит вызовов инструментов."
                    audit.log_agent_event(cfg["crm"]["db_path"], "tool_limit",
                                          session_id=sid,
                                          payload={"limit": limits["max_tool_calls_per_task"]})
                    break
                tool_count += len(res.tool_calls)
                llm_messages.append({
                    "role": "assistant", "content": res.content or "",
                    "tool_calls": [{"id": tc["id"], "type": "function",
                                    "function": {"name": tc["name"],
                                                 "arguments": json.dumps(tc["arguments"],
                                                                         ensure_ascii=False)}}
                                   for tc in res.tool_calls]})
                asked = False
                for tc in res.tool_calls:
                    output = execute_learning_tool(cfg, state, sid, tc, draft_cards)
                    llm_messages.append({"role": "tool", "tool_call_id": tc["id"],
                                         "content": json.dumps(output, ensure_ascii=False)})
                    if tc["name"] == "ask_clarification":
                        final_text = output.get("question") or final_text
                        asked = True
                if asked:
                    break
                if total_in + total_out > int(limits["max_tokens_per_task"]):
                    final_text = "⚠️ Достигнут лимит токенов на задачу."
                    audit.log_agent_event(cfg["crm"]["db_path"], "token_limit",
                                          session_id=sid,
                                          payload={"limit": limits["max_tokens_per_task"]})
                    break
        except LLMError as e:
            final_text = f"⚠️ LLM недоступен: {e}"

        if not final_text:
            final_text = "(пустой ответ агента)"
        crm.agent_reply(sid, final_text, draft_cards)
        state.add_usage(total_in, total_out, total_cost)
        audit.log_agent_event(cfg["crm"]["db_path"], "chat_reply", session_id=sid,
                              payload={"tools": tool_count, "drafts": len(draft_cards)},
                              tokens_in=total_in, tokens_out=total_out, model=model,
                              tool_calls_count=tool_count, cost_usd=total_cost)
        print(f"[runtime] reply session={sid} tokens={total_in}/{total_out} "
              f"cost=${total_cost:.6f} tools={tool_count} drafts={len(draft_cards)}")


def process_confirmations(cfg: dict, crm: CrmClient, state: State) -> None:
    drafts = state.load_drafts()
    if not drafts:
        return
    changed = False
    for draft_id, d in list(drafts.items()):
        sid = d["session_id"]
        try:
            msgs = crm.session_messages(sid, 0)
        except requests.RequestException as e:
            print(f"[runtime] сеть при проверке подтверждений: {e}")
            continue
        decision = None
        edited = None
        for m in msgs:
            content = m.get("content") or ""
            if m.get("role") == "system" and f"[draft:{draft_id}]" in content:
                if "✅" in content:
                    decision = "approve"
                elif "✏️" in content:
                    decision = "edit"
                    if ":" in content:
                        edited = content.split(":", 1)[1].split(f"[draft:{draft_id}]")[0].strip()
                elif "❌" in content:
                    decision = "reject"
        if not decision:
            continue
        payload = d["payload"]
        if decision in ("approve", "edit"):
            res = tools.finalize_ingestion(cfg["knowledge"]["root"],
                                           payload["book_slug"], payload["chapters"],
                                           confirm=True, edits=edited)
            if res.get("ok"):
                crm.agent_reply(sid, res["report"])
                audit.log_agent_event(cfg["crm"]["db_path"], "ingestion_finalized",
                                      session_id=sid,
                                      payload={"book_slug": payload["book_slug"],
                                               "files": len(res["files"]),
                                               "commit": res.get("commit")})
                print(f"[runtime] ingestion finalized: {payload['book_slug']} "
                      f"files={len(res['files'])} commit={res.get('commit')}")
            else:
                crm.agent_reply(sid, "⚠️ Не удалось записать: " + res.get("error", ""))
                audit.log_agent_event(cfg["crm"]["db_path"], "ingestion_failed",
                                      session_id=sid, payload={"error": res.get("error")})
        elif decision == "reject":
            audit.log_agent_event(cfg["crm"]["db_path"], "ingestion_rejected",
                                  session_id=sid,
                                  payload={"book_slug": payload["book_slug"]})
            print(f"[runtime] ingestion rejected: {payload['book_slug']}")
        del drafts[draft_id]
        changed = True
    if changed:
        state.save_drafts(drafts)


def main() -> None:
    ap = argparse.ArgumentParser(description="Agent runtime (Второй мозг)")
    ap.add_argument("--config", default=str(RUNTIME_DIR / "config.yaml"))
    ap.add_argument("--once", action="store_true", help="один цикл и выход")
    ap.add_argument("--mock", action="store_true", help="заглушка LLM (без API-ключей)")
    ap.add_argument("--interval", type=int, default=0, help="интервал опроса, сек")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    crm = CrmClient(cfg["crm"]["base_url"])
    pw_env = cfg["crm"].get("agent_password_env", "CRM_AGENT_PASSWORD")
    password = os.environ.get(pw_env, "") or "agent123"
    crm.login(cfg["crm"]["agent_user"], password)
    llm = LLMClient(pricing=cfg.get("pricing_usd_per_1m", {}), mock=args.mock)
    state = State(cfg["runtime"]["state_dir"])
    interval = args.interval or int(cfg["runtime"].get("poll_interval_sec", 3))
    print(f"[runtime] старт: CRM={cfg['crm']['base_url']} mode=learning "
          f"model={cfg['model_learning']} mock={args.mock}")

    while True:
        try:
            process_pending(cfg, crm, llm, state)
            process_confirmations(cfg, crm, state)
        except requests.RequestException as e:
            print(f"[runtime] сеть: {e}")
        if args.once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
