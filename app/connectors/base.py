"""Shared connector machinery.

A connector turns items in another system into ExternalDocs: content plus the
access list that system enforces, translated into Company Brain ACL entries.
apply_sync() then makes the local copy match.

Rules every connector follows:
- Mirror the source's permissions, never widen them. If a permission cannot be
  understood or looked up, drop that grant (fewer people see it), and report it.
- Permissions are re-read on every sync, even when content is unchanged.
- Anything the connector can no longer see at the source is deleted locally.
- If a sync fails part-way nothing is deleted, and because each document records
  when it was last re-checked, content that stays unchecked for too long is
  hidden by the access rule (see app/access.py).
"""
from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable

from .. import guardrails, knowledge

MAX_BODY_CHARS = 500_000
MAX_NOTES = 50


class SkipDocument(Exception):
    """Raised by load_body when one document cannot be indexed. The sync carries on."""


@dataclass
class ExternalDoc:
    external_id: str  # globally unique and stable, e.g. "gdrive:<fileId>"
    title: str
    url: str
    acl: list[tuple[str, str]]  # Company Brain ACL entries
    version: str  # changes whenever the content changes
    load_body: Callable[[], str]  # called only when the content is new or changed
    classification: int = 1
    # For tickets and issues: who the tracker says is working on it (emails), its status there, and when it last changed.
    assignees: tuple[str, ...] = ()
    status: str = ""
    updated: str = ""
    # Who wrote or last changed it (emails), where the source says so.
    authors: tuple[str, ...] = ()


@dataclass
class SyncStats:
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    removed: int = 0
    skipped: int = 0
    notes: list[str] = field(default_factory=list)

    def note(self, text: str) -> None:
        if len(self.notes) < MAX_NOTES:
            self.notes.append(text)
        elif len(self.notes) == MAX_NOTES:
            self.notes.append("... more notes omitted")

    def skip(self, text: str) -> None:
        self.skipped += 1
        self.note(text)

    def as_dict(self) -> dict:
        return self.__dict__.copy()


_ISO = re.compile(r"\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?)?")


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")


def changed_when(doc: ExternalDoc) -> str:
    """When the source says this last changed: stated outright, or the date most sources already put in
    the version (a modified time) or the id (a chat channel's day). '' when the source gives no date."""
    for text in (doc.updated, doc.version, doc.external_id):
        found = _ISO.search(text or "")
        if found:
            return found.group(0).replace(" ", "T")
    return ""


def apply_sync(conn: sqlite3.Connection, connector: str, docs: Iterable[ExternalDoc], stats: SyncStats) -> SyncStats:
    """Make local documents for `connector` match `docs`. If iterating `docs`
    raises, the exception propagates and nothing is deleted."""
    seen: set[int] = set()
    seen_external: set[str] = set()
    for doc in docs:
        seen_external.add(doc.external_id)
        row = conn.execute(
            "SELECT id, external_version FROM documents WHERE external_id = ?", (doc.external_id,)
        ).fetchone()
        changed = row is None or row["external_version"] != doc.version
        body = None
        if changed:
            # A file that could not be indexed is not fetched again until it changes at the source.
            failed = conn.execute(
                "SELECT reason FROM connector_skips WHERE external_id = ? AND version = ?",
                (doc.external_id, doc.version),
            ).fetchone()
            if failed is not None:
                stats.skip(f"{doc.title}: {failed['reason']} (unchanged since; not retried)")
                continue
            reason = None
            try:
                body, _ = guardrails.redact(doc.load_body().strip())
            except SkipDocument as exc:
                reason = str(exc)
            else:
                if not body:
                    reason = "no text content"
                elif len(body) > MAX_BODY_CHARS:
                    reason = f"too large to index ({len(body):,} characters)"
            if reason is not None:
                stats.skip(f"{doc.title}: {reason}")
                if row is not None:  # don't leave the previous version's text behind
                    knowledge.delete_document(conn, row["id"])
                conn.execute(
                    "INSERT INTO connector_skips (external_id, connector, version, reason) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (external_id) DO UPDATE SET version = excluded.version, reason = excluded.reason",
                    (doc.external_id, connector, doc.version, reason),
                )
                conn.commit()
                continue
            conn.execute("DELETE FROM connector_skips WHERE external_id = ?", (doc.external_id,))
        when = changed_when(doc)
        if row is None:
            doc_id = knowledge.add_document(
                conn, title=doc.title, body=body, classification=doc.classification, owner_id=None,
                acl=doc.acl, source=connector, connector=connector, external_id=doc.external_id,
                url=doc.url, external_version=doc.version, changed_at=when,
            )
            stats.added += 1
        else:
            doc_id = row["id"]
            knowledge.refresh_external(
                conn, doc_id, acl=doc.acl, classification=doc.classification, url=doc.url,
                title=doc.title if changed else None, body=body, external_version=doc.version,
                changed_at=when or (_now() if changed else None),
            )
            if changed:
                stats.updated += 1
            else:
                stats.unchanged += 1
        seen.add(doc_id)
        conn.execute("DELETE FROM work_items WHERE doc_id = ?", (doc_id,))
        conn.executemany(
            "INSERT OR IGNORE INTO work_items (doc_id, email, status, updated) VALUES (?, ?, ?, ?)",
            [(doc_id, e.strip().lower(), doc.status[:80], (doc.updated or when)[:40]) for e in doc.assignees if e and e.strip()],
        )
        conn.executemany(
            "INSERT OR IGNORE INTO work_items (doc_id, email, status, updated, role) VALUES (?, ?, ?, ?, 'author')",
            [(doc_id, e.strip().lower(), doc.status[:80], (doc.updated or when)[:40]) for e in doc.authors if e and e.strip()],
        )

    stale = [
        r["id"]
        for r in conn.execute("SELECT id FROM documents WHERE connector = ?", (connector,))
        if r["id"] not in seen
    ]
    for doc_id in stale:
        knowledge.delete_document(conn, doc_id)
    stats.removed += len(stale)
    # Forget remembered failures for files that no longer exist at the source.
    for r in conn.execute("SELECT external_id FROM connector_skips WHERE connector = ?", (connector,)).fetchall():
        if r["external_id"] not in seen_external:
            conn.execute("DELETE FROM connector_skips WHERE external_id = ?", (r["external_id"],))
    conn.commit()
    return stats


def forget_failures(conn: sqlite3.Connection, connector: str) -> int:
    """Make the next sync retry every file that previously could not be indexed
    (for example after raising a limit or upgrading a parser)."""
    cur = conn.execute("DELETE FROM connector_skips WHERE connector = ?", (connector,))
    conn.commit()
    return cur.rowcount


def replace_group_members(conn: sqlite3.Connection, groups: dict[str, set[str]]) -> None:
    """Record who belongs to each external group. A group mapped to an empty set
    (lookup failed or genuinely empty) grants access to nobody."""
    for group, members in groups.items():
        conn.execute("DELETE FROM external_group_members WHERE group_email = ?", (group.lower(),))
        conn.executemany(
            "INSERT OR IGNORE INTO external_group_members (group_email, member_email) VALUES (?, ?)",
            [(group.lower(), m.lower()) for m in members],
        )
    conn.commit()
