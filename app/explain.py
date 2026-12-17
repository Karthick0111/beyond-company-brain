"""Why can (or can't) this person read this document?

This is a second, independent implementation of the access rules in app/access.py,
written in plain Python instead of SQL and evaluated one (person, document) pair at a
time. It has two jobs:
  * the admin "access check", which explains a decision in words, and
  * the oracle for app/leakcheck.py, which compares every retrieval path against it.
Because the two implementations share no code, a mistake in either shows up as a
disagreement. Nothing here is used to serve content.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from .access import Principal, label
from .config import settings


def _fresh(doc: sqlite3.Row | dict, now: datetime) -> bool:
    hours = int(settings.connector_max_staleness_hours)
    if not doc["connector"] or hours <= 0:
        return True
    if not doc["synced_at"]:
        return False
    synced = datetime.strptime(doc["synced_at"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return synced >= now - timedelta(hours=hours)


def decide(conn: sqlite3.Connection, p: Principal, doc: sqlite3.Row | dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    email = p.email.lower()
    acl = conn.execute("SELECT kind, ref FROM document_acl WHERE doc_id = ? ORDER BY kind, ref", (doc["id"],)).fetchall()
    teams = {str(t): n for t, n in zip(p.team_ids, p.team_names)}
    entries, matches = [], []
    for a in acl:
        kind, ref = a["kind"], a["ref"]
        if kind == "everyone":
            text, hit = "everyone in the company", True
        elif kind == "team":
            row = conn.execute("SELECT name FROM teams WHERE id = ?", (ref,)).fetchone()
            text, hit = f"team {row['name'] if row else ref}", ref in teams
        elif kind == "role":
            text, hit = f"role {ref}", ref == p.role
        elif kind == "user":
            row = conn.execute("SELECT email FROM users WHERE id = ?", (ref,)).fetchone()
            text, hit = f"{row['email'] if row else 'a removed account'}", ref == str(p.id)
        elif kind == "email":
            text, hit = ref, ref == email
        else:  # group kept in step with an outside system by a connector
            members = {r["member_email"] for r in conn.execute("SELECT member_email FROM external_group_members WHERE group_email = ?", (ref,))}
            text, hit = f"group {ref} ({len(members)} member(s))", email in members
        entries.append(text)
        if hit:
            matches.append(text)

    if p.partner_id is not None:  # another company: only its own partner team counts
        own_team = str(p.team_ids[0]) if p.team_ids else None
        matches = [e for a, e in zip(acl, entries) if a["kind"] == "team" and a["ref"] == own_team]
    owner = p.partner_id is None and doc["owner_id"] is not None and doc["owner_id"] == p.id
    clearance_ok = p.clearance >= doc["classification"]
    fresh = _fresh(doc, now)
    allowed = owner or (clearance_ok and fresh and bool(matches))

    reasons = []
    if owner:
        reasons.append("They own this document.")
    if matches:
        reasons.append("Shared with them through: " + "; ".join(matches) + ".")
    elif not owner:
        reasons.append("Not shared with them: it is shared with " + ("; ".join(entries) if entries else "nobody but its owner") + ".")
    if not owner:
        if clearance_ok:
            reasons.append(f"Clearance is sufficient: their role {p.role} is cleared for {label(p.clearance)}, the document is {label(doc['classification'])}.")
        else:
            reasons.append(f"Clearance is too low: the document is {label(doc['classification'])}, their role {p.role} is cleared only up to {label(p.clearance)}.")
        if not fresh:
            reasons.append(f"Its permissions have not been re-checked at the source in the last {settings.connector_max_staleness_hours} hours, so it is hidden from everyone until the next successful sync.")
    return {"allowed": allowed, "owner": owner, "shared": bool(matches), "clearance_ok": clearance_ok, "fresh": fresh,
            "shared_with": entries, "reasons": reasons}
