"""Append-only audit trail: who asked what, which documents were used, what was denied."""
from __future__ import annotations

import json
import sqlite3

from . import guardrails


def log(conn: sqlite3.Connection, actor_id: int | None, action: str, /, **detail) -> None:
    text, _ = guardrails.redact(json.dumps(detail, default=str, ensure_ascii=False))
    conn.execute(
        "INSERT INTO audit_log (user_id, action, detail) VALUES (?, ?, ?)", (actor_id, action, text)
    )
    conn.commit()
