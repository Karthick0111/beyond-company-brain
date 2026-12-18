"""Jira Cloud connector (issues: summary, description, key fields, unrestricted comments).

Auth: an Atlassian account email + API token (CB_JIRA_EMAIL, CB_JIRA_API_TOKEN)
against CB_JIRA_URL (https://<site>.atlassian.net). That account needs the
"Administer Jira" global permission, because it asks Jira what OTHER people can see.

Who can see a Jira issue depends on the project's permission scheme (groups,
project roles, "reporter only" rules ...) and on issue security levels. Rather
than re-implement those rules, this connector asks Jira itself, for every active
Company Brain user and every issue: "can this person browse this issue?"
(the bulk permission check). The answer becomes the issue's reader list.

  person Jira says can browse the issue        -> can read it here
  person with no matching Jira account          -> reads nothing from Jira
  person whose check fails for any reason       -> reads nothing from Jira
  issue nobody here can browse                  -> not indexed
  comment restricted to a role or group         -> left out of the text

Access is re-checked on every sync, so a new joiner or a permission change in
Jira takes effect at the next sync, not instantly.
"""
from __future__ import annotations

import time
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "jira"
CHECK_BATCH = 1000  # the bulk permission check accepts up to 1000 issues per request
LIST_FIELDS = ["summary", "updated", "project", "assignee", "status"]
BODY_FIELDS = ["summary", "description", "comment", "status", "issuetype", "priority", "assignee", "reporter",
               "labels", "resolution", "environment", "parent"]


class JiraAPI:
    """Thin wrapper over the Jira Cloud REST API v3."""

    def __init__(self, base_url: str, email: str, token: str):
        self.site = base_url.rstrip("/")
        self._http = httpx.Client(timeout=60, auth=(email, token), headers={"Accept": "application/json"})

    def _request(self, method: str, path: str, **kwargs) -> dict | list:
        for attempt in range(6):
            r = self._http.request(method, self.site + path, **kwargs)
            if r.status_code in (429, 502, 503) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def search(self, jql: str) -> Iterator[dict]:
        token, seen = None, set()
        while True:
            body = {"jql": jql, "fields": LIST_FIELDS, "maxResults": 100}
            if token:
                body["nextPageToken"] = token
            data = self._request("POST", "/rest/api/3/search/jql", json=body)
            yield from data.get("issues", [])
            token = data.get("nextPageToken")
            if not token or token in seen:  # a repeated token would loop forever
                return
            seen.add(token)

    def issue(self, issue_id: str) -> dict:
        return self._request("GET", f"/rest/api/3/issue/{issue_id}", params={"fields": ",".join(BODY_FIELDS)})

    def find_account(self, email: str) -> str | None:
        """Account id of the active person with exactly this email, or None."""
        users = self._request("GET", "/rest/api/3/user/search", params={"query": email, "maxResults": 20})
        for u in users:
            if (u.get("emailAddress") or "").lower() == email and u.get("active", True) and u.get("accountType", "atlassian") == "atlassian":
                return u.get("accountId")
        return None

    def browsable(self, account_id: str, issue_ids: list[int]) -> set[int]:
        """Which of these issues Jira says the account can browse."""
        data = self._request("POST", "/rest/api/3/permissions/check", json={
            "accountId": account_id,
            "projectPermissions": [{"permissions": ["BROWSE_PROJECTS"], "issues": issue_ids}],
        })
        allowed: set[int] = set()
        for grant in data.get("projectPermissions", []):
            if grant.get("permission") == "BROWSE_PROJECTS":
                allowed.update(int(i) for i in grant.get("issues", []))
        return allowed


# ---------- content ----------

_BLOCKS = {"paragraph", "heading", "blockquote", "codeBlock", "panel", "rule", "tableRow", "listItem",
           "bulletList", "orderedList", "table", "expand", "mediaSingle", "taskItem", "decisionItem"}


def adf_to_text(node) -> str:
    """Atlassian Document Format (the JSON Jira uses for rich text) to plain text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    out: list[str] = []

    def walk(n: dict) -> None:
        kind = n.get("type")
        attrs = n.get("attrs") or {}
        if kind == "text":
            out.append(n.get("text", ""))
        elif kind == "hardBreak":
            out.append("\n")
        elif kind in ("mention", "status", "emoji", "date"):
            out.append(str(attrs.get("text") or ""))
        elif kind in ("inlineCard", "blockCard"):
            out.append(str(attrs.get("url") or ""))
        if kind == "listItem":
            out.append("- ")
        for child in n.get("content") or []:
            walk(child)
            if kind == "tableRow":
                out.append(" | ")
        if kind in _BLOCKS:
            out.append("\n")

    walk(node)
    lines = [line.strip().removesuffix("|").strip() for line in "".join(out).splitlines()]
    text = "\n".join(lines)
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def _name(value) -> str:
    return (value or {}).get("displayName") or (value or {}).get("name") or ""


def issue_text(issue: dict) -> str:
    f = issue.get("fields", {})
    facts = [
        ("Type", _name(f.get("issuetype"))), ("Status", _name(f.get("status"))),
        ("Resolution", _name(f.get("resolution"))), ("Priority", _name(f.get("priority"))),
        ("Assignee", _name(f.get("assignee"))), ("Reporter", _name(f.get("reporter"))),
        ("Labels", ", ".join(f.get("labels") or [])),
        ("Parent", (f.get("parent") or {}).get("key", "")),
    ]
    parts = ["\n".join(f"{k}: {v}" for k, v in facts if v)]
    for heading, field in (("Description", "description"), ("Environment", "environment")):
        text = adf_to_text(f.get(field))
        if text:
            parts.append(f"{heading}:\n{text}")
    comments = []
    for c in (f.get("comment") or {}).get("comments", []):
        if c.get("visibility"):
            continue  # restricted to a role or group: not everyone who sees the issue sees this
        text = adf_to_text(c.get("body"))
        if text:
            comments.append(f"{_name(c.get('author')) or 'Someone'} ({(c.get('created') or '')[:10]}): {text}")
    if comments:
        parts.append("Comments:\n" + "\n".join(comments))
    return "\n\n".join(p for p in parts if p)


# ---------- sync ----------

def build_jql() -> str:
    if settings.jira_jql:
        return settings.jira_jql
    clauses = []
    if settings.jira_projects:
        clauses.append("project in (" + ", ".join(f'"{p.upper()}"' for p in settings.jira_projects) + ")")
    clauses.append(f"updated >= -{settings.jira_lookback_days}d")
    return " AND ".join(clauses) + " ORDER BY updated DESC"


def collect(api, stats: SyncStats, user_emails: list[str]) -> Iterator[ExternalDoc]:
    issues = {int(i["id"]): i for i in api.search(build_jql())}
    ids = sorted(issues)
    readers: dict[int, set[str]] = {i: set() for i in ids}
    unmatched = failed = 0
    accounts: dict[str, str] = {}  # Jira account id -> our person's email
    for email in sorted({e.lower() for e in user_emails}):
        try:
            account = api.find_account(email)
            if account is None:
                unmatched += 1
                continue
            accounts[account] = email
            for start in range(0, len(ids), CHECK_BATCH):
                batch = ids[start:start + CHECK_BATCH]
                # Only trust ids we asked about, whatever the response contains.
                for issue_id in api.browsable(account, batch) & set(batch):
                    readers[issue_id].add(email)
        except httpx.HTTPError:
            failed += 1
            for seen in readers.values():
                seen.discard(email)  # a half-finished check counts as no access at all
    if failed:
        stats.note(
            f"Jira would not say what {failed} person/people can see, so they get no Jira access here. "
            "If this is everyone, the sync account probably lacks the 'Administer Jira' permission."
        )
    if unmatched:
        stats.note(f"{unmatched} Company Brain user(s) have no Jira account with a matching, visible email; they see nothing from Jira")

    hidden = 0
    for issue_id in ids:
        issue = issues[issue_id]
        if not readers[issue_id]:
            hidden += 1
            continue
        fields = issue.get("fields", {})
        key = issue.get("key", str(issue_id))
        yield ExternalDoc(
            external_id=f"jira:{issue_id}",
            title=f"{key}: {fields.get('summary') or 'Untitled'}",
            url=f"{api.site}/browse/{key}",
            acl=[("email", e) for e in sorted(readers[issue_id])],
            version=f"{fields.get('updated', '')}:{key}",
            load_body=lambda i=issue_id: issue_text(api.issue(str(i))),
            classification=settings.jira_classification,
            assignees=tuple(e for e in [accounts.get((fields.get("assignee") or {}).get("accountId"))] if e),
            status=_name(fields.get("status")),
            updated=str(fields.get("updated") or ""),
        )
    if hidden:
        stats.note(f"{hidden} Jira issue(s) were not indexed because nobody with a Company Brain account can view them")


def configured() -> bool:
    return bool(settings.jira_url and settings.jira_email and settings.jira_api_token)


def make_api() -> JiraAPI:
    return JiraAPI(settings.jira_url, settings.jira_email, settings.jira_api_token)
