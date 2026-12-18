"""GitHub connector (issues, pull requests and Markdown docs of an organization's repositories).

Source code is NOT indexed: only issues and pull requests (title, description,
comments) and Markdown files such as README.md and docs/.

Auth: a token for the organization (CB_GITHUB_TOKEN: fine-grained personal access
token or GitHub App installation token) with read access to repository metadata,
contents, issues, pull requests and organization members; CB_GITHUB_ORG names
the organization.

Access follows the repository:
  private repository   -> the people GitHub lists as having access to it (directly, via a team, or as owners)
  internal repository  -> those people plus all organization members
  public repository    -> everyone (it is readable by the whole internet)
  repository whose access list cannot be read -> skipped

GitHub accounts are personal and carry no work email, so each GitHub login has
to be matched to a Company Brain user. A login is matched, in this order, by
  1. CB_GITHUB_USER_MAP        (login=email pairs you provide)
  2. the organization's SAML single sign-on identities
  3. emails verified on the organization's verified domains (Enterprise Cloud)
Profile emails are never used. A login that cannot be matched gets no access.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "github"
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_DOC_FILES = 300  # Markdown files per repository
MAX_COMMENTS = 200

_MEMBERS_QUERY = """
query($org: String!, $cursor: String) {
  organization(login: $org) {
    membersWithRole(first: 100, after: $cursor) {
      pageInfo { hasNextPage endCursor }
      nodes { login organizationVerifiedDomainEmails(login: $org) }
    }
  }
}"""
_SAML_QUERY = """
query($org: String!, $cursor: String) {
  organization(login: $org) {
    samlIdentityProvider {
      externalIdentities(first: 100, after: $cursor) {
        pageInfo { hasNextPage endCursor }
        nodes { user { login } samlIdentity { nameId } }
      }
    }
  }
}"""


class GitHubAPI:
    """Thin wrapper over the GitHub REST and GraphQL APIs."""

    def __init__(self, token: str, org: str, api_url: str):
        self.org = org
        self.base = api_url.rstrip("/")
        self._http = httpx.Client(timeout=60, headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "company-brain-connector",
        })

    def _send(self, method: str, url: str, **kwargs) -> httpx.Response:
        for attempt in range(6):
            r = self._http.request(method, url, **kwargs)
            limited = r.status_code == 429 or (r.status_code == 403 and "Retry-After" in r.headers)
            if (limited or r.status_code in (502, 503)) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r
        raise RuntimeError("unreachable")

    def _paged(self, path: str, params: dict | None = None) -> Iterator[dict]:
        url, params = self.base + path, {"per_page": 100, **(params or {})}
        while url:
            r = self._send("GET", url, params=params)
            yield from r.json()
            url, params = r.links.get("next", {}).get("url"), None

    def _graphql(self, query: str, path: list[str]) -> Iterator[dict]:
        cursor = None
        while True:
            data = self._send("POST", self.base + "/graphql", json={"query": query, "variables": {"org": self.org, "cursor": cursor}}).json()
            if data.get("errors"):
                raise httpx.HTTPError(str(data["errors"])[:200])
            node = data.get("data") or {}
            for key in path:
                node = (node or {}).get(key)
            if not node:
                return
            yield from node.get("nodes") or []
            if not node.get("pageInfo", {}).get("hasNextPage"):
                return
            cursor = node["pageInfo"]["endCursor"]

    def repos(self) -> Iterator[dict]:
        return self._paged(f"/orgs/{self.org}/repos", {"type": "all"})

    def collaborators(self, full_name: str) -> set[str]:
        return {u["login"].lower() for u in self._paged(f"/repos/{full_name}/collaborators", {"affiliation": "all"})}

    def org_members(self) -> set[str]:
        return {u["login"].lower() for u in self._paged(f"/orgs/{self.org}/members")}

    def saml_emails(self) -> dict[str, set[str]]:
        found: dict[str, set[str]] = {}
        for n in self._graphql(_SAML_QUERY, ["organization", "samlIdentityProvider", "externalIdentities"]):
            login, name_id = (n.get("user") or {}).get("login"), (n.get("samlIdentity") or {}).get("nameId")
            if login and name_id:
                found.setdefault(login.lower(), set()).add(name_id.lower())
        return found

    def verified_domain_emails(self) -> dict[str, set[str]]:
        return {n["login"].lower(): {e.lower() for e in n.get("organizationVerifiedDomainEmails") or []}
                for n in self._graphql(_MEMBERS_QUERY, ["organization", "membersWithRole"])}

    def issues(self, full_name: str, since: str) -> Iterator[dict]:
        """Issues and pull requests updated since the given time."""
        return self._paged(f"/repos/{full_name}/issues", {"state": "all", "since": since, "sort": "updated"})

    def issue_comments(self, full_name: str, number: int) -> list[dict]:
        out = []
        for c in self._paged(f"/repos/{full_name}/issues/{number}/comments"):
            out.append(c)
            if len(out) >= MAX_COMMENTS:
                break
        return out

    def markdown_files(self, full_name: str, branch: str) -> tuple[list[tuple[str, str]], bool]:
        """([(path, blob sha)], truncated?) for Markdown files on the default branch."""
        data = self._send("GET", f"{self.base}/repos/{full_name}/git/trees/{branch}", params={"recursive": "1"}).json()
        files = [(t["path"], t["sha"]) for t in data.get("tree", [])
                 if t.get("type") == "blob" and t["path"].lower().endswith((".md", ".mdx")) and t.get("size", 0) <= 1_000_000]
        return files, bool(data.get("truncated"))

    def file_text(self, full_name: str, path: str, ref: str) -> str:
        r = self._send("GET", f"{self.base}/repos/{full_name}/contents/{path}", params={"ref": ref},
                       headers={"Accept": "application/vnd.github.raw+json"})
        return r.text


def parse_user_map(raw: str, stats: SyncStats) -> dict[str, set[str]]:
    """CB_GITHUB_USER_MAP: 'login=email' pairs separated by commas, semicolons or new lines."""
    found: dict[str, set[str]] = {}
    for entry in filter(None, (e.strip() for e in re.split(r"[,;\n]", raw))):
        login, _, email = (part.strip() for part in entry.partition("="))
        if login and _EMAIL.match(email):
            found.setdefault(login.lstrip("@").lower(), set()).add(email.lower())
        else:
            stats.note(f"CB_GITHUB_USER_MAP: did not understand {entry[:60]!r}; entry ignored")
    return found


def login_emails(api, stats: SyncStats) -> dict[str, set[str]]:
    """GitHub login -> work email(s). An explicit mapping wins over anything looked up."""
    emails: dict[str, set[str]] = {}
    for label, lookup in (("verified-domain emails", api.verified_domain_emails), ("single sign-on identities", api.saml_emails)):
        try:
            for login, found in lookup().items():
                found = {e for e in found if _EMAIL.match(e)}
                if found:
                    emails[login] = found  # SAML (second) replaces verified-domain
        except httpx.HTTPError:
            stats.note(f"GitHub {label} could not be read (they need an organization owner's token and, for some, Enterprise Cloud)")
    emails.update(parse_user_map(settings.github_user_map, stats))
    return emails


def _issue_text(api, full_name: str, issue: dict) -> str:
    kind = "Pull request" if "pull_request" in issue else "Issue"
    facts = [
        (kind, f"#{issue['number']} in {full_name}"), ("State", issue.get("state", "")),
        ("Author", (issue.get("user") or {}).get("login", "")),
        ("Assignees", ", ".join(a["login"] for a in issue.get("assignees") or [])),
        ("Labels", ", ".join(l["name"] if isinstance(l, dict) else str(l) for l in issue.get("labels") or [])),
    ]
    parts = ["\n".join(f"{k}: {v}" for k, v in facts if v), issue.get("body") or ""]
    if issue.get("comments"):
        lines = [f"{(c.get('user') or {}).get('login', 'someone')} ({(c.get('created_at') or '')[:10]}): {c.get('body') or ''}"
                 for c in api.issue_comments(full_name, issue["number"])]
        parts.append("Comments:\n" + "\n\n".join(lines))
    return "\n\n".join(p for p in parts if p.strip())


def _people(emails: dict, logins: list) -> tuple[str, ...]:
    """Our people's emails for these GitHub logins; logins we cannot match to anyone are left out."""
    return tuple(sorted({e for login in logins if login for e in emails.get(login, ())}))


def collect(api, stats: SyncStats, now: datetime | None = None) -> Iterator[ExternalDoc]:
    since = ((now or datetime.now(timezone.utc)) - timedelta(days=settings.github_lookback_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted = {r.lower() for r in settings.github_repos}
    emails = login_emails(api, stats)
    members: set[str] | None = None
    unmatched: set[str] = set()

    for repo in api.repos():
        name, full = repo["name"], repo["full_name"]
        if (wanted and name.lower() not in wanted) or repo.get("disabled"):
            continue
        visibility = repo.get("visibility") or ("private" if repo.get("private", True) else "public")
        if visibility == "public":
            acl = [("everyone", "")]
        else:
            try:
                logins = api.collaborators(full)
                if visibility == "internal":
                    if members is None:
                        members = api.org_members()
                    logins |= members
            except httpx.HTTPError:
                stats.note(f"{full}: could not read who has access; repository skipped")
                continue
            unmatched |= {l for l in logins if l not in emails}
            acl = [("email", e) for e in sorted({e for l in logins for e in emails.get(l, ())})]

        try:
            for issue in api.issues(full, since):
                kind = "PR" if "pull_request" in issue else "Issue"
                yield ExternalDoc(
                    external_id=f"github:{repo['id']}:issue:{issue['number']}",
                    title=f"{name}#{issue['number']}: {issue.get('title') or 'Untitled'} ({kind})",
                    url=issue.get("html_url", ""),
                    acl=acl,
                    version=str(issue.get("updated_at", "")),
                    load_body=lambda issue=issue, full=full: _issue_text(api, full, issue),
                    classification=settings.github_classification,
                    assignees=_people(emails, [a.get("login") for a in issue.get("assignees") or []]),
                    authors=_people(emails, [(issue.get("user") or {}).get("login")]),
                    status=str(issue.get("state") or "").capitalize(),
                    updated=str(issue.get("updated_at") or ""),
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (403, 404, 410):  # 410: issues turned off
                raise

        branch = repo.get("default_branch") or "main"
        try:
            files, truncated = api.markdown_files(full, branch)
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (403, 404, 409):  # 409: empty repository
                raise
            files, truncated = [], False
        if truncated or len(files) > MAX_DOC_FILES:
            stats.note(f"{full}: too many files; only the first {MAX_DOC_FILES} Markdown files were indexed")
        for path, sha in sorted(files, key=lambda f: (f[0].count("/"), f[0]))[:MAX_DOC_FILES]:
            yield ExternalDoc(
                external_id=f"github:{repo['id']}:file:{path}",
                title=f"{name}/{path}",
                url=f"{repo.get('html_url', '')}/blob/{branch}/{path}",
                acl=acl,
                version=sha,
                load_body=lambda full=full, path=path, branch=branch: api.file_text(full, path, branch),
                classification=settings.github_classification,
            )

    if unmatched:
        sample = ", ".join(sorted(unmatched)[:8])
        stats.note(
            f"{len(unmatched)} GitHub account(s) with repository access could not be matched to a work email and get no "
            f"access here ({sample}{', ...' if len(unmatched) > 8 else ''}). Add them to CB_GITHUB_USER_MAP."
        )


def configured() -> bool:
    return bool(settings.github_token and settings.github_org)


def make_api() -> GitHubAPI:
    return GitHubAPI(settings.github_token, settings.github_org, settings.github_api_url)
