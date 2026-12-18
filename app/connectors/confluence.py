"""Confluence Cloud connector (pages; not blog posts or attachments).

Auth: an Atlassian account email + API token (CB_CONFLUENCE_EMAIL,
CB_CONFLUENCE_API_TOKEN) against CB_CONFLUENCE_URL (https://<site>.atlassian.net).
It indexes the pages that account can see, in all spaces or just CB_CONFLUENCE_SPACES.

Who can read a Confluence page = people who can view its space
                                 AND satisfy the view restriction on the page
                                 AND on every parent page that has one.

How that maps to Company Brain access:
  page with no restrictions anywhere above it -> the space's viewers (people by email, groups by membership)
  page with restrictions (own or inherited)   -> exactly the people who pass every layer, by email
  space whose viewers cannot be read          -> space skipped
  group whose members cannot be read          -> that group grants nobody
  person whose email Confluence hides         -> cannot be matched, so gets no access here
Anonymous / "anyone" access is ignored: only named people and groups are mirrored.
"""
from __future__ import annotations

import html
import re
import time
from html.parser import HTMLParser
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "confluence"
GROUP_PREFIX = "confluence:"  # key used in external_group_members


class ConfluenceAPI:
    """Thin wrapper over the Confluence Cloud REST API (v2 for spaces and pages,
    v1 for restrictions, groups and users, which have no v2 read equivalent)."""

    def __init__(self, base_url: str, email: str, token: str):
        self.site = base_url.rstrip("/").removesuffix("/wiki")
        self._http = httpx.Client(timeout=60, auth=(email, token), headers={"Accept": "application/json"})

    def _get(self, path: str, params: dict | None = None) -> dict:
        url = path if path.startswith("http") else self.site + path
        for attempt in range(6):
            r = self._http.get(url, params=params)
            if r.status_code in (429, 502, 503) and attempt < 5:
                time.sleep(min(int(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def _cursor_paged(self, path: str, params: dict) -> Iterator[dict]:
        data = self._get(path, params)
        while True:
            yield from data.get("results", [])
            nxt = data.get("_links", {}).get("next")
            if not nxt:
                return
            data = self._get(nxt)  # relative URL that already carries the cursor

    def _offset_paged(self, path: str, params: dict | None = None, limit: int = 200) -> Iterator[dict]:
        start = 0
        while True:
            data = self._get(path, {**(params or {}), "start": start, "limit": limit})
            results = data.get("results", [])
            yield from results
            if len(results) < limit:
                return
            start += len(results)

    def spaces(self, keys: tuple[str, ...] = ()) -> Iterator[dict]:
        params = {"limit": 250, "status": "current"}
        if keys:
            params["keys"] = ",".join(k.upper() for k in keys)
        return self._cursor_paged("/wiki/api/v2/spaces", params)

    def space_viewers(self, space_id: str) -> tuple[set[str], set[str], list[str]]:
        """(account ids, group ids, other principal types) that may view the space."""
        users, groups, other = set(), set(), []
        for item in self._cursor_paged(f"/wiki/api/v2/spaces/{space_id}/permissions", {"limit": 250}):
            op = item.get("operation", {})
            if op.get("key") != "read" or op.get("targetType") != "space":
                continue
            principal = item.get("principal", {})
            if principal.get("type") == "user":
                users.add(principal["id"])
            elif principal.get("type") == "group":
                groups.add(principal["id"])
            else:
                other.append(str(principal.get("type")))
        return users, groups, other

    def pages(self, space_id: str) -> Iterator[dict]:
        return self._cursor_paged(f"/wiki/api/v2/spaces/{space_id}/pages", {"limit": 250, "status": "current"})

    def page_body(self, page_id: str) -> str:
        data = self._get(f"/wiki/api/v2/pages/{page_id}", {"body-format": "storage"})
        return data.get("body", {}).get("storage", {}).get("value", "")

    def read_restrictions(self, page_id: str) -> tuple[set[str], set[str]]:
        """(account ids, group ids) named in the page's own view restriction; both empty = unrestricted."""
        data = self._get(
            f"/wiki/rest/api/content/{page_id}/restriction/byOperation/read",
            {"expand": "restrictions.user,restrictions.group"},
        )
        restrictions = data.get("restrictions", {})
        users = {u["accountId"] for u in restrictions.get("user", {}).get("results", []) if u.get("accountId")}
        groups = {g["id"] for g in restrictions.get("group", {}).get("results", []) if g.get("id")}
        return users, groups

    def group_members(self, group_id: str) -> dict[str, str]:
        """account id -> email ('' when Confluence hides it) for real people in the group."""
        return {
            u["accountId"]: (u.get("email") or "").lower()
            for u in self._offset_paged(f"/wiki/rest/api/group/{group_id}/membersByGroupId")
            if u.get("accountId") and u.get("accountType", "atlassian") == "atlassian"
        }

    def user_email(self, account_id: str) -> str:
        return (self._get("/wiki/rest/api/user", {"accountId": account_id}).get("email") or "").lower()


class _TextExtractor(HTMLParser):
    """Confluence 'storage format' (XHTML plus macros) to readable text."""

    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote", "pre"}
    HIDDEN = {"ac:parameter", "style", "script"}  # macro settings, not content

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in self.HIDDEN:
            self._hidden += 1
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in self.HIDDEN:
            self._hidden = max(0, self._hidden - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.out.append(data)

    def unknown_decl(self, data):
        # Code and plain-text macros keep their content in <![CDATA[ ... ]]>.
        if data.startswith("CDATA[") and not self._hidden:
            self.out.append("\n" + data[len("CDATA["):] + "\n")


def storage_to_text(storage: str) -> str:
    parser = _TextExtractor()
    parser.feed(storage)
    parser.close()
    text = html.unescape("".join(parser.out)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n[ |]*\n", "\n\n", text)
    text = re.sub(r"^ \| ", "", text, flags=re.M)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


class _Directory:
    """Resolves Confluence accounts and groups to emails, once per sync, failing closed."""

    def __init__(self, api, stats: SyncStats):
        self.api, self.stats = api, stats
        self._emails: dict[str, str] = {}
        self._groups: dict[str, set[str]] = {}
        self.hidden = 0

    def email(self, account_id: str) -> str:
        if account_id not in self._emails:
            try:
                self._emails[account_id] = self.api.user_email(account_id)
            except httpx.HTTPError:
                self._emails[account_id] = ""
            if not self._emails[account_id]:
                self.hidden += 1
        return self._emails[account_id]

    def group(self, group_id: str) -> set[str]:
        if group_id not in self._groups:
            try:
                members = self.api.group_members(group_id)
            except httpx.HTTPError:
                members = {}
                self.stats.note(f"Could not read members of Confluence group {group_id}; it grants access to nobody")
            for account_id, email in members.items():
                if account_id not in self._emails:
                    self._emails[account_id] = email
                    self.hidden += not email
            self._groups[group_id] = {e for e in members.values() if e}
        return self._groups[group_id]

    def emails(self, users: set[str], groups: set[str]) -> set[str]:
        found = {self.email(u) for u in users} - {""}
        for g in groups:
            found |= self.group(g)
        return found

    def group_table(self) -> dict[str, set[str]]:
        return {GROUP_PREFIX + gid: members for gid, members in self._groups.items()}


def collect(api, stats: SyncStats, group_table: dict[str, set[str]]) -> Iterator[ExternalDoc]:
    directory = _Directory(api, stats)
    for space in api.spaces(settings.confluence_spaces):
        key, name = space.get("key", "?"), space.get("name", "")
        try:
            view_users, view_groups, other = api.space_viewers(space["id"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code in (401, 403, 404):
                stats.note(f"Space {key}: could not read who can view it; space skipped")
                continue
            raise
        if other:
            stats.note(f"Space {key}: ignored view grants of unsupported kinds: {', '.join(sorted(set(other)))}")
        if not view_users and not view_groups:
            stats.note(f"Space {key}: no named people or groups can view it; space skipped")
            continue

        pages = {p["id"]: p for p in api.pages(space["id"])}
        own: dict[str, tuple[set[str], set[str]] | None] = {}  # None = could not be read

        def restriction(page_id: str):
            if page_id not in own:
                try:
                    own[page_id] = api.read_restrictions(page_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code not in (401, 403, 404):
                        raise
                    own[page_id] = None
            return own[page_id]

        for page in pages.values():
            title = page.get("title", "Untitled")
            # Collect the view restriction of this page and of every ancestor that has one.
            layers, unreadable, cursor, hops = [], False, page["id"], 0
            while cursor and hops < 100:
                r = restriction(cursor)
                if r is None:
                    unreadable = True
                    break
                if r[0] or r[1]:
                    layers.append(r)
                parent = pages.get(cursor, {}).get("parentId")
                if parent and parent not in pages:
                    # A parent that is not a page we listed (a folder, or something we cannot
                    # see): we cannot know what it restricts, so do not guess.
                    unreadable = True
                    break
                cursor, hops = parent, hops + 1
            if unreadable:
                stats.skip(f"{key} / {title}: could not read its restrictions, or it sits under a folder or hidden parent")
                continue

            if layers:
                allowed = directory.emails(view_users, view_groups)
                for users, groups in layers:
                    allowed &= directory.emails(users, groups)
                acl = [("email", e) for e in sorted(allowed)]
            else:
                acl = [("email", e) for e in sorted(directory.emails(view_users, set()))]
                for g in sorted(view_groups):
                    directory.group(g)  # make sure its membership is recorded
                    acl.append(("group", GROUP_PREFIX + g))

            version = page.get("version", {}).get("number", "")
            yield ExternalDoc(
                external_id=f"confluence:{page['id']}",
                title=f"{title} ({name or key})",
                url=api.site + "/wiki" + page.get("_links", {}).get("webui", ""),
                acl=acl,
                version=f"{version}:{title}",
                load_body=lambda pid=page["id"]: storage_to_text(api.page_body(pid)),
                classification=settings.confluence_classification,
                updated=str(page.get("version", {}).get("when") or page.get("version", {}).get("createdAt") or ""),
            )

    if directory.hidden:
        stats.note(
            f"{directory.hidden} Confluence account(s) have hidden email addresses and could not be matched; "
            "they get no access here through Confluence"
        )
    group_table.update(directory.group_table())


def configured() -> bool:
    return bool(settings.confluence_url and settings.confluence_email and settings.confluence_api_token)


def make_api() -> ConfluenceAPI:
    return ConfluenceAPI(settings.confluence_url, settings.confluence_email, settings.confluence_api_token)
