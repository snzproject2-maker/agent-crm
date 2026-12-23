#!/usr/bin/env python3
"""Рантайм ИИ-агента «Второй мозг».

Этап 2.1: профиль learning (ingestion книг, gpt-4o-mini).
Этап 2.2: профиль work (знания из диалога, задачи CRM, gpt-4o).

Цикл: poll CRM (/api/chat/pending?mode=learning|work) → LLM + tools →
ответ в чат (/api/chat/agent-reply) → ожидание подтверждения → запись
файлов в knowledge/..., INDEX.md, git-commit [agent].
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import sqlite3
import subprocess
import time
from datetime import date, datetime
from pathlib import Path
from typing import Any

import requests
import yaml

import audit
import context_builder
import engineering_client
import engineering_tasks
import pdf_memory
import structural_register
import tools
from llm_client import LLMClient, LLMError

RUNTIME_DIR = Path(__file__).resolve().parent


def load_config(path: Path) -> dict:
    cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    base = path.resolve().parent
    cfg["crm"]["base_url"] = (os.environ.get("CRM_BASE_URL") or cfg["crm"]["base_url"]).rstrip("/")
    cfg["crm"]["db_path"] = str((base / cfg["crm"]["db_path"]).resolve())
    cfg["knowledge"]["root"] = str((base / cfg["knowledge"]["root"]).resolve())
    cfg["runtime"]["state_dir"] = str((base / cfg["runtime"]["state_dir"]).resolve())
    # этап 3.5: путь к векторному индексу (agent-brain/index.db)
    idx = cfg.get("index") or {}
    cfg["index"] = dict(idx)
    cfg["index"]["db_path"] = str(
        (base / idx.get("db_path", "../agent-brain/index.db")).resolve())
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

    def attachment_bytes(self, aid: int) -> tuple[bytes, str]:
        """Скачать файл вложения (для передачи изображений в vision-модель)."""
        r = self.s.get(self.base + f"/api/chat/attachment/{aid}", timeout=30)
        r.raise_for_status()
        mime = (r.headers.get("Content-Type") or "").split(";")[0].strip()
        return r.content, mime

    def agent_reply(self, sid: int, content: str, tool_calls: list | None = None) -> None:
        r = self.s.post(self.base + "/api/chat/agent-reply",
                        json={"session_id": sid, "content": content,
                              "tool_calls": tool_calls or []}, timeout=15)
        r.raise_for_status()

    # --- задачи (профиль work) -------------------------------------------
    def tasks(self) -> list[dict]:
        r = self.s.get(self.base + "/api/tasks", timeout=15)
        r.raise_for_status()
        return r.json().get("tasks", [])

    def task(self, tid: int) -> dict:
        r = self.s.get(self.base + f"/api/tasks/{tid}", timeout=15)
        if r.status_code == 404:
            raise LookupError("задача не найдена")
        r.raise_for_status()
        return r.json().get("task", {})

    def move_task(self, tid: int, to: str) -> dict:
        r = self.s.post(self.base + f"/api/tasks/{tid}/move", json={"to": to}, timeout=15)
        if r.status_code >= 400:
            raise RuntimeError(r.json().get("error", r.text[:200]))
        return r.json()

    def comment_task(self, tid: int, body: str) -> None:
        r = self.s.post(self.base + f"/api/tasks/{tid}/comments",
                        json={"body": body}, timeout=15)
        if r.status_code >= 400:
            raise RuntimeError(r.json().get("error", r.text[:200]))

    # --- сервисные эндпоинты удалённого рантайма (ноутбук) ----------------
    def llm_config(self) -> dict:
        r = self.s.get(self.base + "/api/agent/llm-config", timeout=15)
        r.raise_for_status()
        return r.json()

    def post_event(self, body: str) -> None:
        r = self.s.post(self.base + "/api/agent/events", json={"body": body}, timeout=15)
        r.raise_for_status()


class State:
    """Состояние рантайма: черновики (ingestion/knowledge) + дневной расход."""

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


# --- исполнение инструментов -------------------------------------------------------
def _execute_search_knowledge(cfg: dict, sid: int, args: dict) -> dict:
    """search_knowledge (этап 3.5): гибридный поиск + аудит [agent] каждого вызова."""
    query = str(args.get("query") or "").strip()
    try:
        k = int(args.get("k") or 5)
    except (TypeError, ValueError):
        k = 5
    t0 = time.monotonic()
    items: list[dict] = []
    error = ""
    try:
        items = tools.search_knowledge(
            query, k, index_db_path=(cfg.get("index") or {}).get("db_path"))
    except Exception as exc:  # noqa: BLE001
        error = str(exc)
    duration_ms = int((time.monotonic() - t0) * 1000)
    try:
        audit.log_agent_event(
            cfg["crm"]["db_path"], "search_knowledge", session_id=sid,
            payload={"query": query, "k": k, "returned_count": len(items),
                     "duration_ms": duration_ms})
    except Exception:  # noqa: BLE001 — аудит не должен ронять инструмент
        pass
    if error:
        return {"ok": False, "error": error}
    return {"ok": True, "items": items, "count": len(items)}


def _execute_read_knowledge(cfg: dict, args: dict) -> dict:
    """read_knowledge (этап 3.5): чтение файла knowledge/ (whitelist .md)."""
    path = str(args.get("path") or "")
    try:
        content = tools.read_knowledge(path, knowledge_root=cfg["knowledge"]["root"])
    except (ValueError, FileNotFoundError) as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "path": path, "content": content}


def execute_learning_tool(cfg: dict, state: State, sid: int,
                          tc: dict, draft_cards: list[dict]) -> dict:
    name = tc.get("name", "")
    args = tc.get("arguments") or {}
    kroot = cfg["knowledge"]["root"]
    if name == "list_knowledge":
        return {"items": tools.list_knowledge(kroot, type=args.get("type"),
                                              query=args.get("query"))}
    if name == "search_knowledge":
        return _execute_search_knowledge(cfg, sid, args)
    if name == "read_knowledge":
        return _execute_read_knowledge(cfg, args)
    if name == "propose_ingestion":
        try:
            res = tools.propose_ingestion(args.get("book_slug", ""),
                                          args.get("chapters") or [])
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        drafts = state.load_drafts()
        if res["card"]["id"] in drafts:
            res["card"]["id"] += f"-{len(drafts) + 1}"
        drafts[res["card"]["id"]] = {"session_id": sid, "kind": "ingestion",
                                     "payload": res["payload"],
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


def execute_work_tool(cfg: dict, crm: CrmClient, state: State, sid: int,
                      tc: dict, draft_cards: list[dict]) -> dict:
    name = tc.get("name", "")
    args = tc.get("arguments") or {}
    kroot = cfg["knowledge"]["root"]
    if name == "list_knowledge":
        return {"items": tools.list_knowledge(kroot, type=args.get("type"),
                                              query=args.get("query"))}
    if name == "search_knowledge":
        return _execute_search_knowledge(cfg, sid, args)
    if name == "read_knowledge":
        return _execute_read_knowledge(cfg, args)
    if name == "propose_knowledge":
        try:
            res = tools.propose_knowledge(args.get("files") or [])
        except ValueError as e:
            return {"ok": False, "error": str(e)}
        drafts = state.load_drafts()
        if res["card"]["id"] in drafts:
            res["card"]["id"] += f"-{len(drafts) + 1}"
        drafts[res["card"]["id"]] = {"session_id": sid, "kind": "knowledge",
                                     "payload": res["payload"],
                                     "created": datetime.now().isoformat(timespec="seconds")}
        state.save_drafts(drafts)
        draft_cards.append(res["card"])
        return {"ok": True, "draft_id": res["card"]["id"],
                "note": "черновик показан пользователю справа; запись — после подтверждения"}
    if name == "finalize_knowledge":
        return {"ok": False, "reason": "требуется подтверждение пользователя "
                                       "(кнопка «Подтвердить» в интерфейсе)"}
    if name == "ask_clarification":
        return tools.ask_clarification(args.get("question", ""))
    if name in ("update_task", "request_review"):
        try:
            tid = int(args.get("task_id"))
        except (TypeError, ValueError):
            return {"ok": False, "error": "нужен числовой task_id"}
        try:
            task = crm.task(tid)
        except LookupError:
            return {"ok": False, "error": f"задача #{tid} не найдена"}
        except requests.RequestException as e:
            return {"ok": False, "error": f"CRM недоступна: {e}"}
        if task.get("status") == "done":
            return {"ok": False, "error": "задача завершена (done) — изменения запрещены"}
        if name == "update_task":
            to = str(args.get("status") or "")
            if to not in ("in_progress", "review"):
                return {"ok": False, "error": "допустимы статусы только in_progress / review"}
            comment = (args.get("comment") or "").strip()
        else:
            to = "review"
            comment = str(args.get("reason") or "").strip() or "Готово к проверке"
        try:
            crm.move_task(tid, to)
            if comment:
                crm.comment_task(tid, comment)
        except (RuntimeError, requests.RequestException) as e:
            return {"ok": False, "error": str(e)}
        audit.log_agent_event(cfg["crm"]["db_path"],
                              "request_review" if name == "request_review" else "update_task",
                              session_id=sid, task_id=tid,
                              payload={"to": to, "comment": comment[:200]})
        return {"ok": True, "task_id": tid, "status": to, "comment": comment}
    return {"ok": False, "error": f"неизвестный инструмент: {name}"}


# --- escalation (этап 2.3) ---------------------------------------------------------
UNSURE_MARKERS = ("не уверен", "не знаю точно", "затрудняюсь", "не могу быть уверен",
                  "uncertain", "not sure")
REJECTED_MARKERS = ("отклонен", "отклонён", "отклонил", "на доработк", "/reject")
HIGH_PRIORITY_MARKERS = ("priority: high", "приоритет: высокий", "срочно", "#high")


_LLM_CFG: dict = {"roles": {}, "providers": []}


def refresh_llm_cfg(cfg: dict, crm: CrmClient) -> None:
    """Роли и провайдеры LLM: локальная БД CRM (Kali) или API CRM (ноутбук)."""
    global _LLM_CFG
    db = cfg["crm"]["db_path"]
    if os.path.exists(db):
        try:
            con = sqlite3.connect(db, timeout=5)
            roles = {r: m for r, m in con.execute("SELECT role, model FROM llm_roles")}
            provs = []
            for name, prov, base, en, mj, env in con.execute(
                    "SELECT name, provider, base_url, enabled, models_json, env_key "
                    "FROM llm_providers"):
                try:
                    models = json.loads(mj or "[]")
                except Exception:
                    models = []
                provs.append({"name": name, "provider": prov, "base_url": base,
                              "enabled": bool(en), "models": models, "env_key": env})
            con.close()
            _LLM_CFG = {"roles": roles, "providers": provs}
            return
        except sqlite3.Error:
            pass
    try:
        remote = crm.llm_config()
        _LLM_CFG = {"roles": remote.get("roles", {}),
                    "providers": remote.get("providers", [])}
    except Exception:
        _LLM_CFG = {"roles": {}, "providers": []}


def role_model(cfg: dict, role: str, fallback: str) -> str:
    m = _LLM_CFG.get("roles", {}).get(role)
    return str(m) if m else str(fallback)


def model_route(model: str) -> dict:
    """provider/base_url/env_key для модели из llm_providers (пусто — дефолт клиента)."""
    for p in _LLM_CFG.get("providers", []):
        if p.get("enabled") and model in (p.get("models") or []):
            return {"provider": p.get("provider"), "base_url": p.get("base_url"),
                    "env_key": p.get("env_key")}
    return {}


def get_escalation_model(cfg: dict) -> str:
    """Модель escalation из llm_roles CRM (o1 / Claude / deepseek), фолбэк — config."""
    return role_model(cfg, "escalation", str(cfg.get("model_escalation", "o1")))


def detect_escalation(user_content: str, reply_text: str, tool_count: int,
                      max_chain: int) -> str | None:
    """Триггеры escalation: «не уверен» / review отклонён / priority high /
    длинная цепочка tool-calls без результата (> N)."""
    low_reply = (reply_text or "").lower()
    if any(k in low_reply for k in UNSURE_MARKERS):
        return "unsure"
    low_user = (user_content or "").lower()
    if any(k in low_user for k in HIGH_PRIORITY_MARKERS):
        return "priority_high"
    if any(k in low_user for k in REJECTED_MARKERS):
        return "review_rejected"
    if tool_count > max_chain:
        return "long_tool_chain"
    return None


# --- обработка сообщений -----------------------------------------------------------
def _handle_mode(cfg: dict, crm: CrmClient, llm: LLMClient, state: State,
                 mode: str) -> None:
    limits = cfg["limits"]
    if mode == "learning":
        model = role_model(cfg, "student", cfg["model_learning"])
        tool_schemas = tools.LEARNING_TOOLS

        def executor(tc: dict, cards: list[dict], sid: int) -> dict:
            return execute_learning_tool(cfg, state, sid, tc, cards)
    else:
        model = role_model(cfg, "architect", cfg["model_work"])
        tool_schemas = tools.WORK_TOOLS

        def executor(tc: dict, cards: list[dict], sid: int) -> dict:
            return execute_work_tool(cfg, crm, state, sid, tc, cards)

    route = model_route(model)
    vision_ok = context_builder.model_supports_vision(route.get("provider"), model)
    for item in crm.pending(mode):
        sid = item["session_id"]
        usage = state.load_usage()
        if usage["cost_usd"] >= float(limits["max_cost_per_day_usd"]):
            crm.agent_reply(sid, "⚠️ Дневной лимит стоимости LLM исчерпан — попробуйте завтра.")
            audit.log_agent_event(cfg["crm"]["db_path"], "limit_exceeded", session_id=sid,
                                  payload={"limit": limits["max_cost_per_day_usd"]})
            continue

        history = crm.session_messages(sid, after=0)
        # текущее (pending) сообщение уже есть в истории — исключаем, чтобы не дублировать;
        # его вложения передаём в контекст через format_user_content
        if history and item.get("message_id") and history[-1].get("id") == item["message_id"]:
            history = history[:-1]
        attachments = item.get("attachments") or []
        engineering_files = {a["id"]: a for m in [*history, item] for a in m.get("attachments") or []
                             if Path(a["filename"]).suffix.lower() in engineering_client.FORMATS}
        lira_models = {a["id"]: a for m in [*history, item] for a in m.get("attachments") or []
                       if mode == "work" and Path(a["filename"]).suffix.lower() == ".lir"}
        documents = {}
        pdf_errors = []
        for msg in [*history, {"attachments": attachments}]:
            for att in msg.get("attachments") or []:
                if not str(att.get("filename", "")).lower().endswith(".pdf"):
                    continue
                aid = att.get("id")
                if aid in documents or not aid:
                    continue
                try:
                    documents[aid] = pdf_memory.Document.load(
                        state.dir, crm.base, sid, att, crm.attachment_bytes)
                except (OSError, ValueError, subprocess.SubprocessError, requests.RequestException) as exc:
                    pdf_errors.append(f"{att['filename']}: постраничное чтение недоступно ({type(exc).__name__})")
        # Индексированный файл вводим один раз как карту страниц; старый
        # механизм извлечения остаётся резервом при ошибке конвертации.
        def remaining(items):
            return [a for a in items if a.get("id") not in documents]
        attachments = remaining(attachments)
        history = [dict(m, attachments=remaining(m.get("attachments") or [])) for m in history]
        user_images: list[dict] = []
        vision_ids: set[int] = set()
        if vision_ok and attachments:
            for a in attachments:
                if str(a.get("kind") or "") != "image":
                    continue
                if len(user_images) >= context_builder.MAX_VISION_IMAGES:
                    break
                try:
                    aid = int(a.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if not aid:
                    continue
                try:
                    blob, mime = crm.attachment_bytes(aid)
                except Exception as exc:  # noqa: BLE001
                    print(f"[runtime] не удалось скачать изображение #{aid}: {exc}")
                    continue
                if not blob or len(blob) > context_builder.MAX_VISION_IMAGE_BYTES:
                    print(f"[runtime] изображение #{aid} пропущено (размер {len(blob)} байт)")
                    continue
                mime = mime or str(a.get("mime") or "image/png")
                b64 = base64.b64encode(blob).decode("ascii")
                user_images.append({"data_url": f"data:{mime};base64,{b64}",
                                    "filename": str(a.get("filename") or f"image-{aid}")})
                vision_ids.add(aid)
        user_content = context_builder.format_user_content(
            item.get("content") or "", attachments,
            vision_available=vision_ok, vision_included_ids=vision_ids)
        idx_db = (cfg.get("index") or {}).get("db_path")
        for aid, doc in documents.items():
            user_content += (f"\nPDF {doc.filename}, attachment_id={aid}, страниц: {len(doc.pages)}\n"
                             + doc.overview(20000 // len(documents)))
        if engineering_files:
            user_content += "\nИнженерные вложения для inspect_engineering_file: " + json.dumps(
                {aid:a["filename"] for aid,a in engineering_files.items()}, ensure_ascii=False)
        if lira_models:
            user_content += "\nМодели для расчёта через run_lira_model: " + json.dumps(
                {aid: a["filename"] for aid, a in lira_models.items()}, ensure_ascii=False)
        if pdf_errors:
            user_content += "\n" + "\n".join(pdf_errors)
        if mode == "learning":
            messages = context_builder.build_learning_messages(
                user_content, history, cfg["knowledge"]["root"],
                index_db_path=idx_db, user_images=user_images,
                knowledge_query=item.get("content") or "", vision_available=vision_ok)
        else:
            try:
                task_rows = crm.tasks()
            except requests.RequestException:
                task_rows = None
            messages = context_builder.build_work_messages(
                user_content, history, cfg["knowledge"]["root"], tasks=task_rows,
                index_db_path=idx_db, user_images=user_images,
                knowledge_query=item.get("content") or "", vision_available=vision_ok)
        llm_messages: list[dict] = list(messages)

        schedule = ""
        if mode == "work" and documents and structural_register.requested(item.get("content")):
            schedule = structural_register.register(documents)
            if schedule and structural_register.standalone_request(item.get("content")):
                # Публикуем проверяемые текстовые выписки. Свободный пересказ
                # способен приписать общепроектное решение отдельному зданию.
                crm.agent_reply(sid, schedule, [])
                audit.log_agent_event(cfg["crm"]["db_path"], "structural_register",
                                      session_id=sid, payload={"documents": len(documents)})
                continue
            if schedule:
                llm_messages.append({"role": "user", "content":
                    "Автоматические выписки для проверки по документу:\n" + schedule})
                llm_messages[0]["content"] += (
                    "\nСистема отдельно приложит дословные выписки к ответу. "
                    "Составь по каждому зданию отдельные строки: элемент, параметр, значение, источник "
                    "(PDF-страница), уточнить, определить расчётом. Если привязка спорна, отметь это. "
                    "Не требуй готовое армирование в качестве исходного данного для его подбора.")
        available_tools = [*tool_schemas, engineering_client.TOOL] if engineering_files else tool_schemas
        if lira_models:
            available_tools = [*available_tools, engineering_client.SOLVE_TOOL]
        if documents:
            available_tools = [*available_tools, pdf_memory.PDF_TOOL]
            llm_messages[0]["content"] += (
                "\nPDF хранится постранично. Карта листов — ориентир. Перед выводами используй "
                "inspect_pdf для нужных страниц; для геометрии запроси изображение плана или разреза. "
                "Цитируй номер PDF-страницы, различай надпись, изображение, допущение и результат расчёта. "
                "Сначала сверь перечень объектов и конструктивные решения в пояснительной записке с планами каждого здания. "
                "Для каждого элемента приводи проверяемое значение или короткую цитату со страницей. Перед заявлением об отсутствии данных проверь также текст остальных страниц. "
                "Раздели заданное, требующее уточнения и искомое. Если просят подобрать армирование или выпустить КЖ, готовые схемы и чертежи — результат работы; не требуй их как исходные данные. "
                "Указывай недостающие исходные данные поэлементно. Не выдавай описание проекта за расчёт.")
        total_in = total_out = 0
        total_cost = 0.0
        tool_count = 0
        draft_cards: list[dict] = []
        final_text = ""
        try:
            read_images = 0
            force_summary = False
            for _step in range(7):
                finishing = bool(documents) and (force_summary or _step == 5)
                res = llm.chat(llm_messages, tools=None if finishing else available_tools, model=model,
                               provider=route.get("provider"),
                               base_url=route.get("base_url"),
                               env_key=route.get("env_key"))
                total_in += res.tokens_in
                total_out += res.tokens_out
                total_cost += res.cost_usd
                if res.content:
                    final_text = res.content
                if not res.tool_calls:
                    break
                if not documents and tool_count + len(res.tool_calls) > int(limits["max_tool_calls_per_task"]):
                    final_text = "⚠️ Достигнут лимит вызовов инструментов."
                    audit.log_agent_event(cfg["crm"]["db_path"], "tool_limit", session_id=sid,
                                          payload={"limit": limits["max_tool_calls_per_task"]})
                    break
                llm_messages.append({
                    "role": "assistant", "content": res.content or "",
                    "tool_calls": [{"id": tc["id"], "type": "function",
                                    "function": {"name": tc["name"],
                                                 "arguments": json.dumps(tc["arguments"],
                                                                         ensure_ascii=False)}}
                                   for tc in res.tool_calls]})
                asked = False
                page_images = []
                for tc in res.tool_calls:
                    if tool_count >= int(limits["max_tool_calls_per_task"]):
                        llm_messages.append({"role":"tool", "tool_call_id":tc["id"],
                                             "content":"Лимит чтений. Ответь по уже полученным страницам."})
                        force_summary = True
                        continue
                    tool_count += 1
                    if engineering_files and tc["name"] == "inspect_engineering_file":
                        output = engineering_client.inspect(tc.get("arguments") or {}, engineering_files,
                                                            crm.attachment_bytes)
                    elif lira_models and tc["name"] == "run_lira_model":
                        output = engineering_client.solve(tc.get("arguments") or {}, lira_models, crm.attachment_bytes)
                    elif documents and tc["name"] == "inspect_pdf":
                        try:
                            args = tc.get("arguments") or {}
                            doc = documents[int(args["attachment_id"])]
                            if args.get("page"):
                                output, image = doc.read(int(args["page"]), int(args.get("offset", 0)),
                                                         bool(args.get("image")) and vision_ok and read_images < 4)
                                if image:
                                    page_images.append(image)
                                    read_images += 1
                                output["image_attached"] = bool(image)
                            else:
                                output = {"matches": doc.search(str(args.get("query", "")))}
                        except (ValueError, TypeError, KeyError, OSError, subprocess.SubprocessError) as exc:
                            output = {"ok": False, "error": f"Не удалось прочитать страницу: {type(exc).__name__}"}
                    else:
                        output = executor(tc, draft_cards, sid)
                    print(f"[runtime] tool {tc['name']} -> "
                          f"{'ok' if output.get('ok', True) else output.get('error', 'fail')}")
                    llm_messages.append({"role": "tool", "tool_call_id": tc["id"],
                                         "content": json.dumps(output, ensure_ascii=False)})
                    if tc["name"] == "ask_clarification":
                        final_text = output.get("question") or final_text
                        asked = True
                for image in page_images:
                    llm_messages.append(context_builder._user_message(image["filename"], [image]))
                if asked:
                    break
                if total_in + total_out > int(limits["max_tokens_per_task"]):
                    if documents:
                        force_summary = True
                        continue
                    final_text = "⚠️ Достигнут лимит токенов на задачу."
                    audit.log_agent_event(cfg["crm"]["db_path"], "token_limit", session_id=sid,
                                          payload={"limit": limits["max_tokens_per_task"]})
                    break
        except LLMError as e:
            final_text = f"⚠️ LLM недоступен: {e}"

        if not final_text:
            final_text = "(пустой ответ агента)"
        max_chain = int(cfg.get("escalation", {}).get("max_tool_calls_without_result", 3))
        esc_reason = None
        if not final_text.startswith("⚠️"):
            esc_reason = detect_escalation(item["content"], final_text, tool_count, max_chain)
        if esc_reason and not (documents and esc_reason == "long_tool_chain" and final_text):
            esc_model = get_escalation_model(cfg)
            esc_route = model_route(esc_model)
            try:
                esc_res = llm.escalate(llm_messages, model=esc_model,
                                       provider=esc_route.get("provider"),
                                       base_url=esc_route.get("base_url"),
                                       env_key=esc_route.get("env_key"))
                total_in += esc_res.tokens_in
                total_out += esc_res.tokens_out
                total_cost += esc_res.cost_usd
                if esc_res.content:
                    final_text = esc_res.content
                audit.log_agent_event(cfg["crm"]["db_path"], "escalation", session_id=sid,
                                      payload={"reason": esc_reason, "from_model": model,
                                               "to_model": esc_model},
                                      tokens_in=esc_res.tokens_in, tokens_out=esc_res.tokens_out,
                                      model=esc_model, cost_usd=esc_res.cost_usd)
                print(f"[runtime] escalation session={sid} reason={esc_reason} "
                      f"model={esc_model}")
            except LLMError as e:
                audit.log_agent_event(cfg["crm"]["db_path"], "escalation_failed",
                                      session_id=sid,
                                      payload={"reason": esc_reason, "error": str(e)})
        if schedule:
            final_text = schedule + "\n\nРазбор по объектам\n" + final_text
        crm.agent_reply(sid, final_text, draft_cards)
        state.add_usage(total_in, total_out, total_cost)
        audit.log_agent_event(cfg["crm"]["db_path"], "chat_reply", session_id=sid,
                              payload={"mode": mode, "tools": tool_count,
                                       "drafts": len(draft_cards)},
                              tokens_in=total_in, tokens_out=total_out, model=model,
                              tool_calls_count=tool_count, cost_usd=total_cost)
        print(f"[runtime] {mode} reply session={sid} tokens={total_in}/{total_out} "
              f"cost=${total_cost:.6f} tools={tool_count} drafts={len(draft_cards)}")


def process_pending(cfg: dict, crm: CrmClient, llm: LLMClient, state: State) -> None:
    _handle_mode(cfg, crm, llm, state, "learning")
    _handle_mode(cfg, crm, llm, state, "work")


# --- обработка подтверждений -------------------------------------------------------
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
        kind = d.get("kind", "ingestion")
        payload = d["payload"]
        if decision in ("approve", "edit"):
            if kind == "knowledge":
                res = tools.finalize_work_knowledge(cfg["knowledge"]["root"],
                                                    payload["files"], confirm=True, edits=edited)
            else:
                res = tools.finalize_ingestion(cfg["knowledge"]["root"],
                                               payload["book_slug"], payload["chapters"],
                                               confirm=True, edits=edited)
            if res.get("ok"):
                crm.agent_reply(sid, res["report"])
                audit.log_agent_event(cfg["crm"]["db_path"],
                                      "knowledge_finalized" if kind == "knowledge"
                                      else "ingestion_finalized",
                                      session_id=sid,
                                      payload={"files": len(res["files"]),
                                               "commit": res.get("commit")})
                print(f"[runtime] {kind} finalized: files={len(res['files'])} "
                      f"commit={res.get('commit')}")
            else:
                crm.agent_reply(sid, "⚠️ Не удалось записать: " + res.get("error", ""))
                audit.log_agent_event(cfg["crm"]["db_path"], "finalize_failed",
                                      session_id=sid, payload={"error": res.get("error")})
        elif decision == "reject":
            audit.log_agent_event(cfg["crm"]["db_path"],
                                  "knowledge_rejected" if kind == "knowledge"
                                  else "ingestion_rejected",
                                  session_id=sid, payload={"kind": kind})
            print(f"[runtime] {kind} rejected: {draft_id}")
        del drafts[draft_id]
        changed = True
    if changed:
        state.save_drafts(drafts)


# --- MODE EXECUTION: интеграция с задачами (этап 2.4) ------------------------------
def execute_task(cfg: dict, crm: CrmClient, llm: LLMClient, state: State,
                 dry_run: bool = False) -> bool:
    """Взять одну задачу в статусе assigned (queue), выполнить через LLM+инструменты.
    Возвращает True, если задача была найдена."""
    limits = cfg["limits"]
    assigned = cfg.get("execution", {}).get("assigned_status", "queue")
    tasks = crm.tasks()
    candidates = [t for t in tasks if t.get("operation") and t.get("claimable")
                  and t["status"] in ("queue", "in_progress")]
    if candidates:
        if dry_run:
            print(f"[runtime] инженерная задача #{candidates[0]['id']}: {candidates[0]['operation']}")
        else:
            engineering_tasks.execute(crm, candidates[0])
        return True
    candidates = [t for t in tasks if not t.get("operation") and t.get("status") == assigned]
    if not candidates:
        print(f"[runtime] задач в статусе '{assigned}' нет")
        return False
    task = candidates[0]
    tid = int(task["id"])
    if not dry_run:
        usage = state.load_usage()
        if usage["cost_usd"] >= float(limits["max_cost_per_day_usd"]):
            audit.log_agent_event(cfg["crm"]["db_path"], "limit_exceeded", task_id=tid,
                                  payload={"limit": limits["max_cost_per_day_usd"]})
            print("[runtime] дневной лимит стоимости достигнут — задача не взята")
            return True

    llm_messages = context_builder.build_execution_messages(
        task, cfg["knowledge"]["root"],
        index_db_path=(cfg.get("index") or {}).get("db_path"))
    model = role_model(cfg, "architect", cfg["model_work"])
    route = model_route(model)
    total_in = total_out = tool_count = 0
    total_cost = 0.0
    final_text = ""
    planned: list[dict] = []

    if not dry_run:
        crm.move_task(tid, "in_progress")
        crm.comment_task(tid, "🤖 Агент взял задачу в работу.")
        audit.log_agent_event(cfg["crm"]["db_path"], "task_taken", task_id=tid,
                              payload={"from": assigned, "to": "in_progress"})
        print(f"[runtime] задача #{tid} взята в работу")

    try:
        for _step in range(6):
            res = llm.chat(llm_messages, tools=tools.WORK_TOOLS, model=model,
                           provider=route.get("provider"),
                           base_url=route.get("base_url"),
                           env_key=route.get("env_key"))
            total_in += res.tokens_in
            total_out += res.tokens_out
            total_cost += res.cost_usd
            if res.content:
                final_text = res.content
            if not res.tool_calls:
                break
            if tool_count + len(res.tool_calls) > int(limits["max_tool_calls_per_task"]):
                final_text = "⚠️ Достигнут лимит вызовов инструментов."
                audit.log_agent_event(cfg["crm"]["db_path"], "tool_limit", task_id=tid,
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
            for tc in res.tool_calls:
                if dry_run:
                    planned.append({"tool": tc["name"], "arguments": tc["arguments"]})
                    output = {"ok": True, "dry_run": True, "would_call": tc["name"]}
                else:
                    output = execute_work_tool(cfg, crm, state, 0, tc, [])
                    print(f"[runtime] tool {tc['name']} -> "
                          f"{'ok' if output.get('ok', True) else output.get('error', 'fail')}")
                llm_messages.append({"role": "tool", "tool_call_id": tc["id"],
                                     "content": json.dumps(output, ensure_ascii=False)})
            if total_in + total_out > int(limits["max_tokens_per_task"]):
                final_text = "⚠️ Достигнут лимит токенов на задачу."
                audit.log_agent_event(cfg["crm"]["db_path"], "token_limit", task_id=tid,
                                      payload={"limit": limits["max_tokens_per_task"]})
                break
    except LLMError as e:
        final_text = f"⚠️ LLM недоступен: {e}"

    if dry_run:
        print(f"[runtime] DRY-RUN задача #{tid} «{task.get('title', '')[:60]}»")
        print("  план действий:", json.dumps(planned, ensure_ascii=False))
        print("  финальный ответ:", (final_text or "")[:300])
        audit.log_agent_event(cfg["crm"]["db_path"], "task_dry_run", task_id=tid,
                              payload={"title": task.get("title", ""), "planned": planned},
                              tokens_in=total_in, tokens_out=total_out, model=model,
                              tool_calls_count=tool_count, cost_usd=0.0)
        return True

    if final_text:
        try:
            crm.comment_task(tid, "🤖 " + final_text[:1000])
        except (RuntimeError, requests.RequestException):
            pass
    state.add_usage(total_in, total_out, total_cost)
    audit.log_agent_event(cfg["crm"]["db_path"], "task_executed", task_id=tid,
                          payload={"tools": tool_count},
                          tokens_in=total_in, tokens_out=total_out, model=model,
                          tool_calls_count=tool_count, cost_usd=total_cost)
    print(f"[runtime] задача #{tid} обработана: tokens={total_in}/{total_out} "
          f"cost=${total_cost:.6f} tools={tool_count}")
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description="Agent runtime (Второй мозг)")
    ap.add_argument("--config", default=str(RUNTIME_DIR / "config.yaml"))
    ap.add_argument("--tasks", action="store_true",
                    help="режим исполнения задач CRM (assigned/queue)")
    ap.add_argument("--once", action="store_true",
                    help="один цикл: одна задача (--tasks) или один опрос чата")
    ap.add_argument("--dry-run", action="store_true",
                    help="без реального OpenAI и без изменений CRM (в режиме --tasks)")
    ap.add_argument("--mock", action="store_true", help="заглушка LLM (без API-ключей)")
    ap.add_argument("--interval", type=int, default=0, help="интервал опроса, сек")
    args = ap.parse_args()

    cfg = load_config(Path(args.config))
    crm = CrmClient(cfg["crm"]["base_url"])
    pw_env = cfg["crm"].get("agent_password_env", "CRM_AGENT_PASSWORD")
    password = os.environ.get(pw_env, "") or "agent123"
    crm.login(cfg["crm"]["agent_user"], password)
    audit.set_remote(crm.post_event)
    refresh_llm_cfg(cfg, crm)
    llm = LLMClient(pricing=cfg.get("pricing_usd_per_1m", {}),
                    mock=(args.mock or args.dry_run))
    state = State(cfg["runtime"]["state_dir"])
    interval = args.interval or int(cfg["runtime"].get("poll_interval_sec", 3))

    if args.tasks:
        assigned = cfg.get("execution", {}).get("assigned_status", "queue")
        t_interval = args.interval or int(cfg.get("execution", {}).get("poll_interval_sec", 5))
        print(f"[runtime] режим задач: статус '{assigned}', dry_run={args.dry_run}, "
              f"model={cfg['model_work']}, CRM={cfg['crm']['base_url']}")
        while True:
            try:
                refresh_llm_cfg(cfg, crm)
                execute_task(cfg, crm, llm, state, dry_run=args.dry_run)
            except requests.RequestException as e:
                print(f"[runtime] сеть: {e}")
            if args.once:
                break
            time.sleep(t_interval)
        return

    print(f"[runtime] старт: CRM={cfg['crm']['base_url']} "
          f"models: learning={cfg['model_learning']}, work={cfg['model_work']} "
          f"mock={args.mock}")
    while True:
        try:
            refresh_llm_cfg(cfg, crm)
            process_pending(cfg, crm, llm, state)
            process_confirmations(cfg, crm, state)
        except requests.RequestException as e:
            print(f"[runtime] сеть: {e}")
        if args.once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
