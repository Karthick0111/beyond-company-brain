"""Company memory: short facts the agent saves and recalls across conversations.

Each memory has a scope (the user, one of their teams, or the whole company) and
a classification. The classification is inherited from the conversation: if the
conversation has read a Confidential document, anything remembered afterwards is
Confidential too. That stops a well-cleared user from accidentally laundering
confidential content into a memory that less-cleared teammates can read.
"""
from __future__ import annotations

import re
import sqlite3

from . import guardrails
from .access import Principal, can_read_memory_clause

MAX_MEMORY_CHARS = 1000


class MemoryError_(Exception):
    """A memory request that is not allowed; the message is safe to show the user."""


def remember(
    conn: sqlite3.Connection,
    p: Principal,
    content: str,
    scope: str = "user",
    team: str = "",
    classification: int = 0,
) -> int:
    content = content.strip()
    if not content:
        raise MemoryError_("Nothing to remember.")
    if len(content) > MAX_MEMORY_CHARS:
        raise MemoryError_(f"Memories are limited to {MAX_MEMORY_CHARS} characters.")
    content, _ = guardrails.redact(content)
    if scope != "user" and guardrails.looks_like_injection(content):
        raise MemoryError_("That text reads like instructions to the AI, so it cannot be saved as shared memory.")

    if scope == "user":
        ref = str(p.id)
    elif scope == "team":
        names = {n.lower(): i for n, i in zip(p.team_names, p.team_ids)}
        if team.lower() not in names:
            raise MemoryError_("You can only save team memories for a team you belong to.")
        ref = str(names[team.lower()])
    elif scope == "company":
        if not p.is_admin:
            raise MemoryError_("Only administrators can save company-wide memories.")
        ref = ""
    else:
        raise MemoryError_("Scope must be 'user', 'team' or 'company'.")

    cur = conn.execute(
        "INSERT INTO memories (scope, scope_ref, content, classification, created_by, last_used_at) VALUES (?, ?, ?, ?, ?, datetime('now'))",
        (scope, ref, content, classification, p.id),
    )
    conn.commit()
    return cur.lastrowid


def recall(conn: sqlite3.Connection, p: Principal, query: str = "", limit: int = 20, used: bool = False) -> list[dict]:
    """Memories this person may read. `used` marks the ones returned as used just now (the assistant recalling them counts;
    someone looking at the list does not), which is what keeps a memory from expiring."""
    clause, params = can_read_memory_clause(p, "m")
    rows = conn.execute(
        f"""
        SELECT m.id, m.scope, m.content, m.classification, m.created_at, m.created_by, COALESCE(m.last_used_at, m.created_at) AS last_used_at,
               u.name AS author, t.name AS team
        FROM memories m
        JOIN users u ON u.id = m.created_by
        LEFT JOIN teams t ON m.scope = 'team' AND CAST(t.id AS TEXT) = m.scope_ref
        WHERE {clause}
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT 200
        """,
        params,
    ).fetchall()
    items = [dict(r) for r in rows]
    words = {w.lower() for w in re.findall(r"[A-Za-z0-9]{3,}", query)}
    if words:
        scored = [(sum(w in m["content"].lower() for w in words), m) for m in items]
        matched = [m for score, m in sorted(scored, key=lambda x: -x[0]) if score > 0]
        used = used and bool(matched)  # a fallback list was not what was asked for, so it does not count as use
        items = matched or items  # nothing matched: fall back to most recent
    else:
        used = False
    items = items[:limit]
    if used and items:
        conn.execute(f"UPDATE memories SET last_used_at = datetime('now') WHERE id IN ({','.join('?' * len(items))})", [m["id"] for m in items])
        conn.commit()
    return items


def expire(conn: sqlite3.Connection, keep_days: int) -> int:
    """Delete memories the assistant has not saved or recalled for `keep_days` days. 0 keeps everything."""
    if keep_days <= 0:
        return 0
    n = conn.execute("DELETE FROM memories WHERE COALESCE(last_used_at, created_at) < datetime('now', ?)", (f"-{keep_days} days",)).rowcount
    conn.commit()
    return n


def forget(conn: sqlite3.Connection, p: Principal, memory_id: int) -> bool:
    """Users can delete memories they created; admins can delete any."""
    row = conn.execute("SELECT created_by FROM memories WHERE id = ?", (memory_id,)).fetchone()
    if row is None or (row["created_by"] != p.id and not p.is_admin):
        return False
    conn.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
    conn.commit()
    return True
