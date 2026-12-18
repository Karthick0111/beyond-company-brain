"""Linear connector (issues with their comments; not projects, documents or initiatives).

Auth: a Linear API key (CB_LINEAR_API_KEY). It sees what its owner sees, so the
owner must be a member of every private team you want indexed.

Who can read an issue follows its team, as in Linear:
  public team   -> every active workspace member, plus guests who were added to that team
  private team  -> only that team's members
  guest         -> only the teams they were added to
  deactivated accounts -> nothing
People are matched by the email on their Linear account. Membership is re-read
on every sync.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "linear"
WORKSPACE_GROUP = "linear:workspace"
PAGE = "pageInfo { hasNextPage endCursor }"

_USERS = "query($cursor: String) { users(first: 100, after: $cursor) { nodes { email active guest } %s } }" % PAGE
_TEAMS = "query($cursor: String) { teams(first: 100, after: $cursor) { nodes { id key name private } %s } }" % PAGE
_MEMBERS = "query($id: String!, $cursor: String) { team(id: $id) { members(first: 100, after: $cursor) { nodes { email active guest } %s } } }" % PAGE
_ISSUES = """query($cursor: String, $filter: IssueFilter) {
  issues(first: 50, after: $cursor, filter: $filter) {
    nodes { id identifier title url updatedAt team { id } state { name } assignee { email }
            comments(first: 1, orderBy: updatedAt) { nodes { updatedAt } } }
    %s } }""" % PAGE
_ISSUE = """query($id: String!) { issue(id: $id) {
  description priorityLabel
  state { name } assignee { name } creator { name } project { name } parent { identifier }
  labels { nodes { name } }
  comments(first: 100) { nodes { body createdAt user { name } } } } }"""


class LinearAPI:
    """Thin wrapper over Linear's GraphQL API."""

    def __init__(self, key: str):
        # Personal API keys are sent as-is; OAuth access tokens need "Bearer".
        auth = key if key.startswith("lin_api_") else f"Bearer {key}"
        self._http = httpx.Client(timeout=60, headers={"Authorization": auth, "Content-Type": "application/json"})

    def _query(self, query: str, variables: dict) -> dict:
        for attempt in range(6):
            r = self._http.post("https://api.linear.app/graphql", json={"query": query, "variables": variables})
            limited = r.status_code == 429 or (r.status_code == 400 and "RATELIMITED" in r.text)
            if (limited or r.status_code in (502, 503)) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2 ** (attempt + 1))), 60))
                continue
            r.raise_for_status()
            data = r.json()
            if data.get("errors"):
                raise httpx.HTTPError(str(data["errors"])[:300])
            return data.get("data") or {}
        raise RuntimeError("unreachable")

    def _paged(self, query: str, variables: dict, path: list[str]) -> Iterator[dict]:
        cursor = None
        while True:
            node = self._query(query, {**variables, "cursor": cursor})
            for key in path:
                node = (node or {}).get(key)
            if not node:
                return
            yield from node.get("nodes") or []
            if not node.get("pageInfo", {}).get("hasNextPage"):
                return
            cursor = node["pageInfo"]["endCursor"]

    def users(self) -> Iterator[dict]:
        return self._paged(_USERS, {}, ["users"])

    def teams(self) -> Iterator[dict]:
        return self._paged(_TEAMS, {}, ["teams"])

    def team_members(self, team_id: str) -> Iterator[dict]:
        return self._paged(_MEMBERS, {"id": team_id}, ["team", "members"])

    def issues(self, since: str, team_ids: list[str]) -> Iterator[dict]:
        return self._paged(_ISSUES, {"filter": {"updatedAt": {"gte": since}, "team": {"id": {"in": team_ids}}}}, ["issues"])

    def issue(self, issue_id: str) -> dict:
        return self._query(_ISSUE, {"id": issue_id}).get("issue") or {}


def issue_text(issue: dict) -> str:
    name = lambda v: (v or {}).get("name", "")
    facts = [
        ("Status", name(issue.get("state"))), ("Priority", issue.get("priorityLabel") or ""),
        ("Assignee", name(issue.get("assignee"))), ("Created by", name(issue.get("creator"))),
        ("Project", name(issue.get("project"))), ("Parent", (issue.get("parent") or {}).get("identifier", "")),
        ("Labels", ", ".join(l["name"] for l in (issue.get("labels") or {}).get("nodes", []))),
    ]
    parts = ["\n".join(f"{k}: {v}" for k, v in facts if v), issue.get("description") or ""]
    comments = [f"{name(c.get('user')) or 'Someone'} ({(c.get('createdAt') or '')[:10]}): {c.get('body') or ''}"
                for c in (issue.get("comments") or {}).get("nodes", []) if c.get("body")]
    if comments:
        parts.append("Comments:\n" + "\n\n".join(comments))
    return "\n\n".join(p for p in parts if p.strip())


def _team_group(team_id: str) -> str:
    return f"linear:team:{team_id}".lower()


def collect(api, stats: SyncStats, group_table: dict[str, set[str]], now: datetime | None = None) -> Iterator[ExternalDoc]:
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=settings.linear_lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    usable = lambda u: bool(u.get("email")) and u.get("active", False)
    # Every active full member (guests are excluded: they only see teams they were added to).
    group_table[WORKSPACE_GROUP] = {u["email"].lower() for u in api.users() if usable(u) and not u.get("guest", True)}

    wanted = {k.lower() for k in settings.linear_teams}
    acls: dict[str, list[tuple[str, str]]] = {}
    for team in api.teams():
        if wanted and team.get("key", "").lower() not in wanted:
            continue
        try:
            members = [m for m in api.team_members(team["id"]) if usable(m)]
        except httpx.HTTPError:
            stats.note(f"Linear team {team.get('key')}: could not read its members; team skipped")
            continue
        if team.get("private", True):
            group_table[_team_group(team["id"])] = {m["email"].lower() for m in members}
            acls[team["id"]] = [("group", _team_group(team["id"]))]
        else:
            guests = sorted({m["email"].lower() for m in members if m.get("guest", True)})
            acls[team["id"]] = [("group", WORKSPACE_GROUP)] + [("email", e) for e in guests]

    if not acls:
        stats.note("No Linear teams to index (check CB_LINEAR_TEAMS and what the API key's owner can see)")
        return
    for issue in api.issues(since, sorted(acls)):
        team_id = (issue.get("team") or {}).get("id")
        if team_id not in acls:
            continue  # never index an issue whose team we did not resolve
        last_comment = ((issue.get("comments") or {}).get("nodes") or [{}])[0].get("updatedAt", "")
        yield ExternalDoc(
            external_id=f"linear:{issue['id']}",
            title=f"{issue.get('identifier', '')}: {issue.get('title') or 'Untitled'}",
            url=issue.get("url", ""),
            acl=acls[team_id],
            version=f"{issue.get('updatedAt', '')}|{last_comment}",
            load_body=lambda issue_id=issue["id"]: issue_text(api.issue(issue_id)),
            classification=settings.linear_classification,
            assignees=tuple(e for e in [str((issue.get("assignee") or {}).get("email") or "")] if e),
            status=str((issue.get("state") or {}).get("name") or ""),
            updated=str(issue.get("updatedAt") or ""),
        )


def configured() -> bool:
    return bool(settings.linear_api_key)


def make_api() -> LinearAPI:
    return LinearAPI(settings.linear_api_key)
