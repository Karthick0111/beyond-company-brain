"""The reporting line, and what a manager may see through it.

Who reports to whom is a second kind of access, beside teams, roles and clearance. It
opens exactly one thing: a manager's update on what the people below them are working
on, built from the tickets and issues the trackers say are assigned to those people.

The rules:

  * Only someone ABOVE a person in the reporting line gets that person's update: their
    manager, their manager's manager, and so on. A peer, a manager in another branch,
    someone below them, and an administrator who is not above them get nothing.
  * The reporting line decides WHOSE work is listed. It does not open the tickets
    themselves: an item appears only if the manager may read it anyway (the tracker's
    own permissions and the manager's clearance). Items they may not read are counted,
    not named.
  * It is read fresh on every request, so moving or deactivating someone takes effect
    at once.

The line comes from the admin screen or, when CB_OIDC_MANAGER_CLAIM is set, from the
identity provider at each sign-in.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from . import guardrails
from .access import Principal, can_read_clause, label
from .config import settings

MAX_DEPTH = 12  # deeper than any real company; also what stops a loop left in the data from running forever
MAX_ITEMS = 12  # per person

_DONE = ("done", "closed", "resolved", "complete", "cancel", "merged", "duplicate", "won't", "wont")


class ReportingError(Exception):
    pass


def reports(conn: sqlite3.Connection, manager_id: int) -> list[dict]:
    """Everyone below `manager_id`, nearest first. Inactive people are passed through (the people
    under them still count) but not listed. Each person appears once, at their smallest distance."""
    found: dict[int, dict] = {}
    seen = {manager_id}
    level = [manager_id]
    for depth in range(1, MAX_DEPTH + 1):
        if not level:
            break
        marks = ",".join("?" * len(level))
        rows = conn.execute(
            f"SELECT id, email, name, active, manager_id FROM users WHERE manager_id IN ({marks}) ORDER BY name", level
        ).fetchall()
        level = []
        for r in rows:
            if r["id"] in seen:
                continue
            seen.add(r["id"])
            level.append(r["id"])
            if r["active"]:
                found[r["id"]] = {"id": r["id"], "email": r["email"], "name": r["name"], "depth": depth, "manager_id": r["manager_id"]}
    return list(found.values())


def manages(conn: sqlite3.Connection, manager_id: int, user_id: int) -> bool:
    return any(r["id"] == user_id for r in reports(conn, manager_id))


def count(conn: sqlite3.Connection, manager_id: int) -> int:
    return len(reports(conn, manager_id))


def set_manager(conn: sqlite3.Connection, user_id: int, manager_id: int | None) -> None:
    """Record who `user_id` reports to. Refuses anything that would make a loop."""
    if manager_id is not None:
        if manager_id == user_id:
            raise ReportingError("Nobody reports to themselves")
        if conn.execute("SELECT 1 FROM users WHERE id = ?", (manager_id,)).fetchone() is None:
            raise ReportingError("That manager does not exist")
        above, hops = manager_id, 0
        while above is not None and hops <= MAX_DEPTH:
            if above == user_id:
                raise ReportingError("That would make a loop: the manager you chose already reports to this person")
            row = conn.execute("SELECT manager_id FROM users WHERE id = ?", (above,)).fetchone()
            above, hops = (row["manager_id"] if row else None), hops + 1
    conn.execute("UPDATE users SET manager_id = ? WHERE id = ?", (manager_id, user_id))
    conn.commit()


def _since(days: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")


def _day(value: str) -> str:
    """The date part of whatever the tracker gave us ("2026-12-01T10:00:00.000+0000", "2026-12-01 10:00:00")."""
    return str(value or "")[:10]


def is_done(status: str) -> bool:
    return any(word in status.lower() for word in _DONE)


def _work_of(conn: sqlite3.Connection, viewer: Principal, email: str, since: str) -> dict:
    """What one person has been assigned or has written since `since`, limited to what `viewer` may read."""
    readable, params = can_read_clause(viewer, "d")
    rows = conn.execute(
        "SELECT d.id, d.title, d.url, d.source, d.connector, d.classification, d.flagged, w.status, w.updated, w.role, "
        f"({readable}) AS readable FROM work_items w JOIN documents d ON d.id = w.doc_id "
        "WHERE w.email = ? AND substr(w.updated, 1, 10) >= ? ORDER BY w.updated DESC",
        (*params, email.lower(), since),
    ).fetchall()
    items, hidden = [], 0
    for r in rows:
        if not r["readable"]:
            hidden += 1
            continue
        if len(items) >= MAX_ITEMS:
            continue
        title, _ = guardrails.redact(r["title"])
        items.append({
            "doc_id": r["id"], "title": title, "url": r["url"], "source": r["connector"] or r["source"], "status": r["status"],
            "done": is_done(r["status"]), "authored": r["role"] == "author", "updated": _day(r["updated"]),
            "classification": r["classification"], "classification_label": label(r["classification"]), "flagged": bool(r["flagged"]),
        })
    shown = sum(1 for r in rows if r["readable"])
    return {
        "open": [i for i in items if not i["authored"] and not i["done"]],
        "done": [i for i in items if not i["authored"] and i["done"]],
        "wrote": [i for i in items if i["authored"]],   # opened, wrote or sent by them, not assigned to them
        "more": max(0, shown - len(items)), "hidden": hidden,
    }


def everything(person: dict) -> list[dict]:
    return person["open"] + person["done"] + person["wrote"]


def named(conn: sqlite3.Connection, p: Principal, who: str) -> int | None:
    """The id of the one report `who` names. Naming anyone else gives the same refusal as naming nobody real."""
    who = str(who or "").strip().lower()
    if not who:
        return None
    matches = [r for r in reports(conn, p.id)
               if who == r["email"].lower() or who in r["name"].lower() or r["name"].lower().split(" (")[0] in who]
    if len(matches) != 1:
        raise ReportingError("That person does not report to you")
    return matches[0]["id"]


def team_update(conn: sqlite3.Connection, p: Principal, days: int | None = None, person_id: int | None = None) -> dict:
    """What the people below `p` are working on. `person_id` narrows it to one of them; asking for
    someone who is not below `p` raises ReportingError, with the same words whether or not they exist."""
    days = max(1, min(int(days or settings.team_update_days), 365))
    if p.partner_id is not None:
        raise ReportingError("Not available")
    people = reports(conn, p.id)
    if person_id is not None:
        people = [r for r in people if r["id"] == person_id]
        if not people:
            raise ReportingError("That person does not report to you")
    since = _since(days)
    out = [{"id": person["id"], "name": person["name"], "email": person["email"], "direct": person["depth"] == 1,
            **_work_of(conn, p, person["email"], since)} for person in people]
    return {"days": days, "people": out, "mine": False,
            "classification": max([i["classification"] for person in out for i in everything(person)], default=0)}


def my_work(conn: sqlite3.Connection, p: Principal, days: int | None = None) -> dict:
    """The same view of the asker's own work. Anyone may ask for their own."""
    days = max(1, min(int(days or settings.team_update_days), 365))
    if p.partner_id is not None:
        raise ReportingError("Not available")
    mine = {"id": p.id, "name": p.name, "email": p.email, "direct": True, **_work_of(conn, p, p.email, _since(days))}
    return {"days": days, "people": [mine], "mine": True, "classification": max([i["classification"] for i in everything(mine)], default=0)}


def as_text(update: dict) -> str:
    """The update as chat text. Titles come from other systems, so they are shown as titles and nothing more."""
    if not update["people"]:
        return "Nobody reports to you in Company Brain, so there is no team update to show."
    mine = update.get("mine")
    lines = [f"What you have been working on in the last {update['days']} days, from the systems connected here:" if mine else
             f"What your team has been working on in the last {update['days']} days, from the systems connected here:"]
    for person in update["people"]:
        if not mine:
            lines.append(f"\n**{person['name']}**" + ("" if person["direct"] else " (reports to one of your reports)"))
        if not everything(person):
            lines.append("- Nothing you can open." if person["hidden"] else "- Nothing assigned to or written by them changed in this period."
                         if not mine else "- Nothing assigned to or written by you changed in this period.")
        for heading, key in (("In progress", "open"), ("Finished", "done"), ("Wrote or opened", "wrote")):
            for item in person[key]:
                status = f"{item['status']}, " if item["status"] else ""
                lines.append(f"- {heading}: {item['title']} ({status}updated {item['updated']}) [doc:{item['doc_id']}]")
        if person["more"]:
            lines.append(f"- and {person['more']} more.")
        if person["hidden"]:
            lines.append(f"- {person['hidden']} more item(s) are in places you do not have access to, so they are not listed.")
    lines.append("\nThis comes from what is assigned to or written by " + ("you" if mine else "them") + " in the connected systems."
                 + ("" if mine else " It is visible to you because these people report to you."))
    return "\n".join(lines)
