"""One chat turn, shared by the web app and the Slack and Teams bots, so every surface gets the
same redaction, conversation taint, audit entry and rate limit."""
from __future__ import annotations

import json
import sqlite3
import time
from collections import defaultdict, deque

from . import actions, agent, audit, guardrails
from .access import Principal
from .config import settings


class ChatError(Exception):
    def __init__(self, status: int, message: str):
        self.status, self.message = status, message


_hits: dict[int, deque] = defaultdict(deque)


def _rate_limit(user_id: int) -> None:
    now = time.monotonic()
    window = _hits[user_id]
    while window and now - window[0] > 60:
        window.popleft()
    if len(window) >= settings.rate_limit_per_minute:
        raise ChatError(429, "Too many messages. Please wait a minute.")
    window.append(now)


def handle(conn: sqlite3.Connection, p: Principal, message: str, conversation_id: int | None = None, channel: str = "web") -> dict:
    _rate_limit(p.id)
    text = message.strip()
    if not text:
        raise ChatError(400, "Message is empty")
    if len(text) > settings.max_message_chars:
        raise ChatError(400, f"Message is too long (limit {settings.max_message_chars} characters)")
    # Strip secrets before the text is sent to the model or stored.
    text, input_redactions = guardrails.redact(text)

    if conversation_id is None:
        cur = conn.execute("INSERT INTO conversations (user_id, title) VALUES (?, ?)", (p.id, text[:80]))
        conv_id, taint = cur.lastrowid, 0
    else:
        conv = conn.execute(
            "SELECT id, taint FROM conversations WHERE id = ? AND user_id = ?", (conversation_id, p.id)
        ).fetchone()
        if conv is None:
            raise ChatError(404, "Conversation not found")
        conv_id, taint = conv["id"], conv["taint"]

    history = [
        dict(r)
        for r in conn.execute(
            "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY id", (conv_id,)
        )
    ]
    started = time.monotonic()
    result = agent.run_turn(conn, p, history, text, taint, conv_id)
    seconds = round(time.monotonic() - started, 3)

    conn.execute("INSERT INTO messages (conversation_id, role, content) VALUES (?, 'user', ?)", (conv_id, text))
    cur = conn.execute(
        "INSERT INTO messages (conversation_id, role, content, sources) VALUES (?, 'assistant', ?, ?)",
        (conv_id, result.answer, json.dumps(result.sources)),
    )
    message_id = cur.lastrowid
    conn.execute("UPDATE conversations SET taint = ? WHERE id = ?", (result.taint, conv_id))
    conn.commit()
    if result.proposed_actions:
        actions.attach(conn, result.proposed_actions, conv_id, message_id)
    audit.log(
        conn,
        p.id,
        "chat",
        channel=channel,
        conversation_id=conv_id,
        message_id=message_id,
        question=text[:500],
        mode=result.mode,
        note=result.note,
        seconds=seconds,
        tool_calls=result.tool_calls,
        actions_proposed=result.proposed_actions,
        documents_used=result.retrieved_doc_ids,
        documents_cited=[s["id"] for s in result.sources],
        input_redactions=input_redactions,
        output_redactions=result.redactions,
    )
    return {
        "conversation_id": conv_id,
        "message_id": message_id,
        "answer": result.answer,
        "sources": result.sources,
        "mode": result.mode,
        "note": result.note if result.mode == "offline" else "",
        "redacted": sorted(set(input_redactions + result.redactions)),
        "pending_partner": result.pending,
        "actions": [actions.get(conn, p, i) for i in result.proposed_actions],
    }
