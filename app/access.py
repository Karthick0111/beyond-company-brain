"""The access model. Everything that reads company data goes through here.

A user may read a document only when BOTH hold:
  1. Need-to-know: the document's ACL names them (everyone / one of their teams /
     their role / them personally, by account or by email / an external group
     such as a Google Group that they belong to), and
  2. Clearance: their role's clearance level >= the document's classification.
The owner can always read their own document. No ACL rows means owner-only.

Content that came from a connector must also be fresh: if its permissions have
not been re-checked at the source within CB_CONNECTOR_MAX_STALENESS_HOURS it is
hidden, so a broken sync fails closed instead of serving out-of-date access.

Being an admin grants user/team/audit management. It is deliberately NOT a
bypass for reading content.

The check is expressed as a SQL fragment so it is applied inside the retrieval
query itself. Data a user may not see is never loaded, so it can never reach
the model's context, a citation, or an error message.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass

from .config import settings

CLASSIFICATIONS = ["Public", "Internal", "Confidential", "Restricted"]


def label(level: int) -> str:
    return CLASSIFICATIONS[max(0, min(3, int(level)))]


@dataclass(frozen=True)
class Principal:
    """The authenticated user, loaded fresh from the database on every request
    so that role/team changes and deactivation take effect immediately."""

    id: int
    email: str
    name: str
    role: str
    clearance: int
    is_admin: bool
    team_ids: tuple[int, ...]
    team_names: tuple[str, ...]
    partner_id: int | None = None  # set when this is another company's assistant, not a person


def load_principal(conn: sqlite3.Connection, user_id: int) -> Principal | None:
    row = conn.execute(
        "SELECT u.*, r.clearance FROM users u JOIN roles r ON r.name = u.role "
        "WHERE u.id = ? AND u.active = 1",
        (user_id,),
    ).fetchone()
    if row is None:
        return None
    teams = conn.execute(
        "SELECT t.id, t.name FROM teams t JOIN user_teams ut ON ut.team_id = t.id "
        "WHERE ut.user_id = ? ORDER BY t.name",
        (user_id,),
    ).fetchall()
    return Principal(
        id=row["id"],
        email=row["email"],
        name=row["name"],
        role=row["role"],
        clearance=row["clearance"],
        is_admin=bool(row["is_admin"]),
        team_ids=tuple(t["id"] for t in teams),
        team_names=tuple(t["name"] for t in teams),
    )


def can_read_clause(p: Principal, alias: str = "d") -> tuple[str, list]:
    """SQL predicate (and its parameters) that is true for documents `p` may read."""
    hours = int(settings.connector_max_staleness_hours)
    if p.partner_id is not None:
        # Another company's assistant. It is not "everyone", has no role and owns nothing:
        # it can read only documents explicitly shared with its own partner team, up to the
        # classification ceiling set for that partner.
        fresh = f"AND ({alias}.connector = '' OR {alias}.synced_at >= datetime('now', '-{hours} hours'))" if hours > 0 else ""
        return (
            f"({alias}.classification <= ? {fresh} AND EXISTS (SELECT 1 FROM document_acl a "
            f"WHERE a.doc_id = {alias}.id AND a.kind = 'team' AND a.ref = ?))",
            [p.clearance, str(p.team_ids[0]) if p.team_ids else "-1"],
        )
    team_refs = [str(t) for t in p.team_ids]
    team_sql = (
        f"(a.kind = 'team' AND a.ref IN ({','.join('?' * len(team_refs))}))" if team_refs else "0"
    )
    fresh_sql = (
        f"AND ({alias}.connector = '' OR {alias}.synced_at >= datetime('now', '-{hours} hours'))"
        if hours > 0
        else ""
    )
    sql = f"""(
        {alias}.owner_id = ?
        OR ({alias}.classification <= ? {fresh_sql} AND EXISTS (
            SELECT 1 FROM document_acl a
            WHERE a.doc_id = {alias}.id AND (
                a.kind = 'everyone'
                OR (a.kind = 'user' AND a.ref = ?)
                OR (a.kind = 'email' AND a.ref = ?)
                OR (a.kind = 'role' AND a.ref = ?)
                OR (a.kind = 'group' AND a.ref IN (
                    SELECT g.group_email FROM external_group_members g WHERE g.member_email = ?))
                OR {team_sql}
            )
        ))
    )"""
    email = p.email.lower()
    return sql, [p.id, p.clearance, str(p.id), email, p.role, email, *team_refs]


def can_read_memory_clause(p: Principal, alias: str = "m") -> tuple[str, list]:
    """Memories are scoped (user / team / company) and also carry a classification:
    the highest classification the conversation had touched when they were saved."""
    if p.partner_id is not None:
        return "0", []  # partner companies never see memories
    team_refs = [str(t) for t in p.team_ids]
    team_sql = (
        f"({alias}.scope = 'team' AND {alias}.scope_ref IN ({','.join('?' * len(team_refs))}))"
        if team_refs
        else "0"
    )
    sql = f"""(
        {alias}.classification <= ? AND (
            {alias}.scope = 'company'
            OR ({alias}.scope = 'user' AND {alias}.scope_ref = ?)
            OR {team_sql}
        )
    )"""
    return sql, [p.clearance, str(p.id), *team_refs]
