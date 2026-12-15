"""Аудит действий рантайма: запись в таблицу events CRM.

Префиксы: [agent] — действия агента, [index] — индексация базы знаний.

Способы записи:
1) локальная БД CRM (db_path существует) — прямой INSERT (Kali);
2) удалённо через CRM API (POST /api/agent/events) — когда рантайм на другой
   машине (ноутбук Mint) и файла БД локально нет; включается set_remote().
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Callable

_REMOTE: Callable[[str], None] | None = None


def set_remote(fn: Callable[[str], None]) -> None:
    """Установить удалённый приёмник событий (например, crm.post_event)."""
    global _REMOTE
    _REMOTE = fn


def log_agent_event(
    db_path: str | Path,
    event_type: str,
    *,
    session_id: int | None = None,
    task_id: int | None = None,
    payload: dict | None = None,
    tokens_in: int = 0,
    tokens_out: int = 0,
    model: str = "",
    tool_calls_count: int = 0,
    cost_usd: float = 0.0,
) -> None:
    parts = [f"[agent] {event_type}"]
    if session_id is not None:
        parts.append(f"session={session_id}")
    if task_id is not None:
        parts.append(f"task={task_id}")
    if model:
        parts.append(f"model={model}")
    parts.append(f"tokens_in={tokens_in} tokens_out={tokens_out}")
    parts.append(f"cost_usd={cost_usd:.6f}")
    if tool_calls_count:
        parts.append(f"tool_calls={tool_calls_count}")
    if payload:
        parts.append("payload=" + json.dumps(payload, ensure_ascii=False)[:1500])
    body = " ".join(parts)

    db_file = Path(db_path)
    if db_file.exists():
        con = sqlite3.connect(str(db_file), timeout=10)
        try:
            row = con.execute(
                "SELECT id FROM users WHERE role='agent' ORDER BY id LIMIT 1"
            ).fetchone()
            uid = row[0] if row else None
            con.execute(
                "INSERT INTO events(user_id, body, created) VALUES(?,?,?)",
                (uid, body, datetime.now().strftime("%Y-%m-%d %H:%M")),
            )
            con.commit()
        finally:
            con.close()
        return
    if _REMOTE is not None:
        _REMOTE(body)
        return
    raise RuntimeError("audit: нет локальной БД CRM и не настроен remote-приёмник")


def log_index_event(db_path: str | Path, event_type: str, *,
                    payload: dict | None = None) -> str:
    """Записать событие индексации знаний в events CRM с префиксом [index].

    ``payload`` — плоский словарь метрик (files, chunks, tokens, cost_usd, ...).
    Возвращает записанное тело события. Бросает RuntimeError, если БД CRM нет.
    """
    parts = [f"[index] {event_type}"]
    if payload:
        for key, value in payload.items():
            if isinstance(value, float):
                parts.append(f"{key}={value:.6f}")
            else:
                parts.append(f"{key}={value}")
    body = " ".join(parts)

    db_file = Path(db_path)
    if not db_file.exists():
        raise RuntimeError(f"audit: БД CRM не найдена: {db_file}")
    con = sqlite3.connect(str(db_file), timeout=10)
    try:
        row = con.execute(
            "SELECT id FROM users WHERE role='agent' ORDER BY id LIMIT 1"
        ).fetchone()
        uid = row[0] if row else None
        con.execute(
            "INSERT INTO events(user_id, body, created) VALUES(?,?,?)",
            (uid, body, datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        con.commit()
    finally:
        con.close()
    return body
