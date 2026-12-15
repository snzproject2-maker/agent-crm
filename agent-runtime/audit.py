"""Аудит действий рантайма: запись в таблицу events CRM с префиксом [agent]."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path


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
    con = sqlite3.connect(str(db_path), timeout=10)
    try:
        row = con.execute(
            "SELECT id FROM users WHERE role='agent' ORDER BY id LIMIT 1"
        ).fetchone()
        uid = row[0] if row else None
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
        con.execute(
            "INSERT INTO events(user_id, body, created) VALUES(?,?,?)",
            (uid, " ".join(parts), datetime.now().strftime("%Y-%m-%d %H:%M")),
        )
        con.commit()
    finally:
        con.close()
