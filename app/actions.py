"""Actions with approval: the assistant may PROPOSE doing something outside Company Brain;
only the person it is working for can make it happen.

How it is kept safe
  * Proposing and doing are separate steps in separate places. The assistant's tool only
    writes a pending row. Execution happens in approve(), which is reachable only from an
    authenticated request by the same person. There is no tool, and no message the model
    can write, that approves anything.
  * What the person sees is exactly what runs: the stored target, title and body. They can
    edit the title and body before approving; edits go through the same checks.
  * An action carries text OUT of Company Brain to a system with its own audience, so:
    secrets are redacted; a conversation that has used material above
    CB_ACTIONS_MAX_CLASSIFICATION cannot propose one; targets must be on an allowlist the
    administrator set; and every ticket says who approved it and that it came through an AI assistant.
  * If the assistant read content this turn that looks like instructions aimed at an AI,
    the proposal carries a warning, because a planted document is the obvious way to make
    it propose something the person did not ask for.
  * Approval is one-way and happens once: the row moves pending -> executing atomically, so
    a double click or a retry cannot file two tickets. Proposals expire after 24 hours.
  * Everything is audited: proposed, approved, cancelled, done, failed.

Kinds (each is on only when its connector is configured AND its allowlist is set):
  jira   -> create an issue in one of CB_ACTIONS_JIRA_PROJECTS
  github -> open an issue in one of CB_ACTIONS_GITHUB_REPOS (in CB_GITHUB_ORG)
  linear -> create an issue for one of CB_ACTIONS_LINEAR_TEAMS (team keys)
  servicenow -> create an incident for one of CB_ACTIONS_SERVICENOW_GROUPS (assignment group names), with the person as caller
"""
from __future__ import annotations

import re
import sqlite3
from typing import Callable

from . import audit, guardrails
from .access import Principal, label
from .config import settings
from .connectors import github, jira, linear, servicenow

MAX_TITLE, MAX_BODY = 200, 8000
MAX_PENDING_PER_USER = 10
MAX_APPROVED_PER_HOUR = 20
EXPIRY_HOURS = 24


class ActionError(Exception):
    def __init__(self, message: str, status: int = 400):
        self.message, self.status = message, status


def _footer(p: Principal) -> str:
    return f"\n\n---\nFiled through Company Brain, an AI assistant, and approved by {p.name} ({p.email})."


def _jira(target: str, title: str, body: str) -> tuple[str, str]:
    api = jira.make_api()
    doc = {"type": "doc", "version": 1, "content": [
        {"type": "paragraph", "content": [{"type": "text", "text": para}]} for para in body.split("\n\n") if para.strip()]}
    created = api._request("POST", "/rest/api/3/issue", json={
        "fields": {"project": {"key": target.upper()}, "summary": title, "description": doc, "issuetype": {"name": settings.actions_jira_issue_type}}})
    return f"{api.site}/browse/{created['key']}", created["key"]


def _github(target: str, title: str, body: str) -> tuple[str, str]:
    api = github.make_api()
    r = api._http.post(f"{api.base}/repos/{api.org}/{target}/issues", json={"title": title, "body": body})
    r.raise_for_status()
    created = r.json()
    return created["html_url"], f"{target}#{created['number']}"


def _linear(target: str, title: str, body: str) -> tuple[str, str]:
    api = linear.make_api()
    teams = api._query("query($key: String!) { teams(filter: {key: {eq: $key}}) { nodes { id } } }", {"key": target.upper()})["teams"]["nodes"]
    if not teams:
        raise RuntimeError(f"Linear has no team with key {target.upper()}")
    out = api._query(
        "mutation($input: IssueCreateInput!) { issueCreate(input: $input) { success issue { identifier url } } }",
        {"input": {"teamId": teams[0]["id"], "title": title, "description": body}})["issueCreate"]
    if not out.get("success"):
        raise RuntimeError("Linear did not create the issue")
    return out["issue"]["url"], out["issue"]["identifier"]


def _servicenow(target: str, title: str, body: str, requester_email: str = "") -> tuple[str, str]:
    return servicenow.create_incident(servicenow.make_api(), target, title, body, requester_email)


# kind -> (label, what a target is, allowlist, connector configured?, executor). Tests swap executors.
KINDS: dict[str, dict] = {
    "jira": {"label": "Jira issue", "target": "project key", "allow": lambda: settings.actions_jira_projects, "ready": jira.configured, "run": _jira},
    "github": {"label": "GitHub issue", "target": "repository", "allow": lambda: settings.actions_github_repos, "ready": github.configured, "run": _github},
    "servicenow": {"label": "ServiceNow incident", "target": "assignment group", "allow": lambda: settings.actions_servicenow_groups,
                   "ready": servicenow.configured, "run": _servicenow, "as_person": True},  # as_person: the executor is also given the approver's email
    "linear": {"label": "Linear issue", "target": "team key", "allow": lambda: settings.actions_linear_teams, "ready": linear.configured, "run": _linear},
}


def enabled() -> dict[str, tuple[str, ...]]:
    """Kinds that can be used right now, with the targets allowed for each."""
    return {k: tuple(v["allow"]()) for k, v in KINDS.items() if v["allow"]() and v["ready"]()}


def _clean(kind: str, target: str, title: str, body: str) -> tuple[str, str, str]:
    allowed = enabled().get(kind)
    if allowed is None:
        raise ActionError(f"{kind!r} actions are not available here.")
    target = target.strip().lower()
    if target not in allowed:
        raise ActionError(f"{target or 'That target'} is not on the list of allowed places: {', '.join(allowed)}.")
    title, _ = guardrails.redact(re.sub(r"\s+", " ", title).strip()[:MAX_TITLE])
    body, _ = guardrails.redact(body.strip()[:MAX_BODY])
    if not title:
        raise ActionError("A title is needed.")
    return target, title, body


def _expire(conn: sqlite3.Connection) -> None:
    conn.execute(f"UPDATE actions SET status = 'expired', decided_at = datetime('now') WHERE status = 'pending' AND created_at < datetime('now', '-{EXPIRY_HOURS} hours')")


def propose(conn: sqlite3.Connection, p: Principal, kind: str, target: str, title: str, body: str, taint: int = 0, flagged: bool = False,
            origin: str = "") -> dict:
    """Record a proposal. Nothing leaves Company Brain here."""
    if p.partner_id is not None:
        raise ActionError("not available")
    if taint > settings.actions_max_classification:
        raise ActionError(f"This conversation has used {label(taint)} material, which is too sensitive to put into a ticket from here. "
                          "Start a new conversation, or file it yourself.")
    target, title, body = _clean(kind, target, title, body)
    _expire(conn)
    if conn.execute("SELECT COUNT(*) AS n FROM actions WHERE user_id = ? AND status = 'pending'", (p.id,)).fetchone()["n"] >= MAX_PENDING_PER_USER:
        raise ActionError("You already have several proposals waiting. Approve or cancel some first.")
    warning = ("The assistant read content that looks like instructions aimed at an AI just before proposing this. "
               "Check that it is something you actually asked for.") if flagged else ""
    warning = " ".join(x for x in (origin, warning) if x)
    cur = conn.execute("INSERT INTO actions (user_id, kind, target, title, body, warning) VALUES (?, ?, ?, ?, ?, ?)", (p.id, kind, target, title, body, warning))
    conn.commit()
    audit.log(conn, p.id, "action_proposed", action_id=cur.lastrowid, kind=kind, target=target, title=title, flagged=flagged)
    return get(conn, p, cur.lastrowid)


def _public(row: sqlite3.Row) -> dict:
    out = {k: row[k] for k in ("id", "kind", "target", "title", "body", "status", "warning", "result_url", "result_ref", "error", "created_at", "conversation_id", "message_id", "resolution_doc_id")}
    out["kind_label"] = KINDS[row["kind"]]["label"] if row["kind"] in KINDS else row["kind"]
    return out


def get(conn: sqlite3.Connection, p: Principal, action_id: int) -> dict:
    row = conn.execute("SELECT * FROM actions WHERE id = ? AND user_id = ?", (action_id, p.id)).fetchone()
    if row is None:
        raise ActionError("No such proposal.", 404)  # same answer whether it is missing or someone else's
    return _public(row)


def list_for(conn: sqlite3.Connection, p: Principal, conversation_id: int | None = None) -> list[dict]:
    _expire(conn)
    conn.commit()
    where, params = ("AND conversation_id = ?", [conversation_id]) if conversation_id is not None else ("", [])
    return [_public(r) for r in conn.execute(f"SELECT * FROM actions WHERE user_id = ? {where} ORDER BY id DESC LIMIT 100", [p.id, *params])]


def attach(conn: sqlite3.Connection, ids: list[int], conversation_id: int, message_id: int) -> None:
    conn.executemany("UPDATE actions SET conversation_id = ?, message_id = ? WHERE id = ?", [(conversation_id, message_id, i) for i in ids])
    conn.commit()


def _decided(conn: sqlite3.Connection, action: dict) -> None:
    """If a partner company asked for this over Totem, tell them the outcome. Never blocks the decision."""
    try:
        from . import totem
        totem.action_decided(conn, action)
    except Exception:
        pass


def cancel(conn: sqlite3.Connection, p: Principal, action_id: int) -> dict:
    get(conn, p, action_id)
    if conn.execute("UPDATE actions SET status = 'cancelled', decided_at = datetime('now') WHERE id = ? AND user_id = ? AND status = 'pending'",
                    (action_id, p.id)).rowcount:
        conn.commit()
        audit.log(conn, p.id, "action_cancelled", action_id=action_id)
        _decided(conn, get(conn, p, action_id))
    return get(conn, p, action_id)


def record_fix(conn: sqlite3.Connection, p: Principal, action_id: int, fix: str) -> dict:
    """The ticket was resolved by a person. Write down what fixed it, so the next person who asks gets the answer.

    Saved as an Internal document everyone in the company can find. Sharing it with other companies is a
    separate decision an administrator makes."""
    from . import knowledge

    action = get(conn, p, action_id)
    fix, _ = guardrails.redact(fix.strip()[:MAX_BODY])
    if action["status"] != "done":
        raise ActionError("A fix can be recorded once the ticket has been created.")
    if len(fix) < 10:
        raise ActionError("Describe what fixed it in a sentence or two.")
    if action["resolution_doc_id"]:
        knowledge.delete_document(conn, action["resolution_doc_id"])
    doc = knowledge.add_document(conn, title=f"Resolved: {action['title']}"[:200], classification=1, owner_id=p.id, acl=[("everyone", "")],
                                 source="resolution", url=action["result_url"] if str(action["result_url"]).startswith("https://") else "",
                                 body=f"Problem: {action['title']}\n\nWhat fixed it: {fix}")  # no ticket number, no original report: this may be shared
    conn.execute("UPDATE actions SET resolution_doc_id = ? WHERE id = ?", (doc, action_id))
    conn.commit()
    audit.log(conn, p.id, "fix_recorded", action_id=action_id, document=doc, ticket=action["result_ref"])
    return get(conn, p, action_id)


def approve(conn: sqlite3.Connection, p: Principal, action_id: int, title: str | None = None, body: str | None = None,
            run: Callable | None = None) -> dict:
    """The person says yes. This is the only place anything is executed."""
    current = get(conn, p, action_id)
    _expire(conn)
    conn.commit()
    if title is not None or body is not None:  # the person edited the draft: same checks as a new proposal
        _, new_title, new_body = _clean(current["kind"], current["target"], title if title is not None else current["title"],
                                        body if body is not None else current["body"])
        conn.execute("UPDATE actions SET title = ?, body = ? WHERE id = ? AND user_id = ? AND status = 'pending'", (new_title, new_body, action_id, p.id))
    if current["kind"] not in enabled() or current["target"] not in enabled()[current["kind"]]:
        raise ActionError("This kind of action has been turned off since it was proposed.")
    recent = conn.execute("SELECT COUNT(*) AS n FROM actions WHERE user_id = ? AND status IN ('done', 'failed', 'executing') AND decided_at >= datetime('now', '-1 hour')",
                          (p.id,)).fetchone()["n"]
    if recent >= MAX_APPROVED_PER_HOUR:
        raise ActionError("You have approved a lot of actions in the last hour. Try again later.", 429)
    # Claim it. Only one request can move a row out of 'pending', so it runs at most once.
    claimed = conn.execute("UPDATE actions SET status = 'executing', decided_at = datetime('now') WHERE id = ? AND user_id = ? AND status = 'pending'",
                           (action_id, p.id)).rowcount
    conn.commit()
    if not claimed:
        state = get(conn, p, action_id)
        if state["status"] in ("done", "executing"):
            return state  # a double click: report what already happened
        raise ActionError(f"This proposal is {state['status']} and can no longer be approved.", 409)
    row = get(conn, p, action_id)
    audit.log(conn, p.id, "action_approved", action_id=action_id, kind=row["kind"], target=row["target"], title=row["title"])
    try:
        kind = KINDS[row["kind"]]
        extra = (p.email,) if run is None and kind.get("as_person") else ()
        url, ref = (run or kind["run"])(row["target"], row["title"], row["body"] + _footer(p), *extra)
    except Exception as exc:
        # Not retried automatically: we cannot know whether the other system created it before failing.
        conn.execute("UPDATE actions SET status = 'failed', error = ? WHERE id = ?", (f"{type(exc).__name__}: {exc}"[:300], action_id))
        conn.commit()
        audit.log(conn, p.id, "action_failed", action_id=action_id, error=type(exc).__name__)
        _decided(conn, get(conn, p, action_id))
        return get(conn, p, action_id)
    conn.execute("UPDATE actions SET status = 'done', result_url = ?, result_ref = ? WHERE id = ?", (str(url)[:500], str(ref)[:100], action_id))
    conn.commit()
    audit.log(conn, p.id, "action_done", action_id=action_id, ref=ref, url=url)
    _decided(conn, get(conn, p, action_id))
    return get(conn, p, action_id)
