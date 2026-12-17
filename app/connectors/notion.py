"""Notion connector.

IMPORTANT DIFFERENCE FROM THE OTHER CONNECTORS: Notion's API does not say who a
page is shared with, so Notion's own sharing cannot be mirrored. Instead an
administrator declares, per Notion section, who may read it here:

  CB_NOTION_ACCESS = <page or database link/id> = <audience>[, <audience>...] ; <next section> = ...

  audiences:  everyone | team:<team name> | role:<role name> | email:<address>
  optional:   class:<public|internal|confidential|restricted>   (default CB_NOTION_CLASSIFICATION)

  example:    https://www.notion.so/Handbook-0123...cdef = everyone ;
              89ab...4567 = team:people, role:executive, class:confidential

Every page at or below a declared section gets that section's audience (the
nearest declared ancestor wins). A page the integration can see that is not
under any declared section is NOT indexed. An audience that names an unknown
team or role grants nobody.

Consequence to understand before mapping a section: everything under it that
the integration can see becomes readable by the whole audience, including
subpages that are shared more narrowly inside Notion. Map sections whose
content really is meant for that audience, and keep private material out of
them (or do not share it with the integration).

Auth: an internal integration token (CB_NOTION_TOKEN) with "Read content". The
integration only sees pages that have been shared with it in Notion.
"""
from __future__ import annotations

import re
import time
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "notion"
_ID = re.compile(r"[0-9a-f]{32,}")
_LEVELS = {"public": 0, "internal": 1, "confidential": 2, "restricted": 3}
MAX_DEPTH = 8
MAX_BLOCKS = 5000


def norm_id(value: str) -> str | None:
    """Notion ids appear dashed, undashed, or at the end of a URL. Returns 32 hex chars."""
    # In a link the id follows the title ("My-Page-<id>"), and a title can end in hex
    # letters, so take the last 32 characters of the final hex run.
    found = _ID.findall(value.split("?")[0].split("#")[0].replace("-", "").lower())
    return found[-1][-32:] if found else None


class NotionAPI:
    """Thin wrapper over the Notion REST API."""

    def __init__(self, token: str, version: str):
        self._http = httpx.Client(
            timeout=60,
            base_url="https://api.notion.com",
            headers={"Authorization": f"Bearer {token}", "Notion-Version": version},
        )

    def _request(self, method: str, path: str, **kwargs) -> dict:
        for attempt in range(6):
            r = self._http.request(method, path, **kwargs)
            if r.status_code in (429, 502, 503) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def search_pages(self) -> Iterator[dict]:
        """Every page (including database rows) shared with the integration."""
        cursor = None
        while True:
            body = {"filter": {"property": "object", "value": "page"}, "page_size": 100}
            if cursor:
                body["start_cursor"] = cursor
            data = self._request("POST", "/v1/search", json=body)
            yield from data.get("results", [])
            if not data.get("has_more"):
                return
            cursor = data.get("next_cursor")

    def block_children(self, block_id: str) -> Iterator[dict]:
        cursor = None
        while True:
            params = {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}
            data = self._request("GET", f"/v1/blocks/{block_id}/children", params=params)
            yield from data.get("results", [])
            if not data.get("has_more"):
                return
            cursor = data.get("next_cursor")

    def database(self, database_id: str) -> dict:
        return self._request("GET", f"/v1/databases/{database_id}")

    def block(self, block_id: str) -> dict:
        return self._request("GET", f"/v1/blocks/{block_id}")


# ---------- access mapping ----------

def parse_access(raw: str, stats: SyncStats) -> dict[str, dict]:
    """CB_NOTION_ACCESS -> {section id: {"audiences": [(kind, name)], "classification": int}}"""
    sections: dict[str, dict] = {}
    for entry in filter(None, (e.strip() for e in raw.replace("\n", ";").split(";"))):
        target, sep, audience_text = entry.rpartition("=")
        section_id = norm_id(target) if sep else None
        if section_id is None:
            stats.note(f"CB_NOTION_ACCESS: could not find a Notion id in {entry[:60]!r}; entry ignored")
            continue
        audiences, classification, bad = [], settings.notion_classification, False
        for item in filter(None, (a.strip() for a in audience_text.split(","))):
            kind, _, name = item.partition(":")
            kind, name = kind.strip().lower(), name.strip()
            if kind == "everyone" and not name:
                audiences.append(("everyone", ""))
            elif kind in ("team", "role", "email") and name:
                audiences.append((kind, name))
            elif kind == "class" and name.lower() in _LEVELS:
                classification = _LEVELS[name.lower()]
            else:
                bad = True
                stats.note(f"CB_NOTION_ACCESS: did not understand {item!r}; that section is not indexed")
        if bad or not audiences:
            # A half-understood rule must not turn into a wider one.
            sections[section_id] = {"audiences": [], "classification": classification}
        else:
            sections[section_id] = {"audiences": audiences, "classification": classification}
    return sections


def resolve_acl(audiences: list[tuple[str, str]], teams: dict[str, int], roles: dict[str, str], stats: SyncStats) -> list[tuple[str, str]] | None:
    """Audience names -> ACL entries. None if any name is unknown (grants nobody)."""
    acl: list[tuple[str, str]] = []
    for kind, name in audiences:
        if kind == "everyone":
            acl.append(("everyone", ""))
        elif kind == "team":
            if name.lower() not in teams:
                stats.note(f"CB_NOTION_ACCESS names unknown team {name!r}; that section is not indexed")
                return None
            acl.append(("team", str(teams[name.lower()])))
        elif kind == "role":
            if name.lower() not in roles:
                stats.note(f"CB_NOTION_ACCESS names unknown role {name!r}; that section is not indexed")
                return None
            acl.append(("role", roles[name.lower()]))
        else:
            acl.append(("email", name.lower()))
    return acl


# ---------- content ----------

def _plain(rich_text: list[dict] | None) -> str:
    return "".join(t.get("plain_text", "") for t in rich_text or [])


def _property_text(prop: dict) -> str:
    kind = prop.get("type")
    value = prop.get(kind)
    if value in (None, [], ""):
        return ""
    if kind in ("rich_text", "title"):
        return _plain(value)
    if kind in ("select", "status"):
        return value.get("name", "")
    if kind == "multi_select":
        return ", ".join(v.get("name", "") for v in value)
    if kind in ("number", "url", "email", "phone_number"):
        return str(value)
    if kind == "checkbox":
        return "yes" if value else "no"
    if kind == "date":
        return " to ".join(filter(None, [value.get("start"), value.get("end")]))
    if kind == "people":
        return ", ".join(p.get("name", "") for p in value if p.get("name"))
    return ""  # formulas, relations, rollups, files: not indexed


def page_title(page: dict) -> str:
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return _plain(prop.get("title")) or "Untitled"
    return "Untitled"


def _properties_text(page: dict) -> str:
    lines = []
    for name, prop in page.get("properties", {}).items():
        if prop.get("type") == "title":
            continue
        text = _property_text(prop)
        if text:
            lines.append(f"{name}: {text}")
    return "\n".join(lines)


_PREFIX = {"heading_1": "# ", "heading_2": "## ", "heading_3": "### ", "bulleted_list_item": "- ",
           "numbered_list_item": "1. ", "quote": "> "}


def _blocks_text(api, block_id: str, depth: int, budget: list[int]) -> list[str]:
    lines: list[str] = []
    for block in api.block_children(block_id):
        budget[0] -= 1
        if budget[0] < 0:
            lines.append("[Page continues; the rest was not indexed]")
            return lines
        kind = block.get("type", "")
        data = block.get(kind) or {}
        if kind in ("child_page", "child_database"):
            continue  # indexed as documents of their own
        indent = "  " * depth
        if kind == "to_do":
            lines.append(f"{indent}[{'x' if data.get('checked') else ' '}] {_plain(data.get('rich_text'))}")
        elif kind == "table_row":
            lines.append(indent + " | ".join(_plain(cell) for cell in data.get("cells", [])))
        elif kind == "equation":
            lines.append(indent + data.get("expression", ""))
        elif "rich_text" in data:
            text = _plain(data["rich_text"])
            if text:
                lines.append(indent + _PREFIX.get(kind, "") + text)
        if block.get("has_children") and depth < MAX_DEPTH:
            lines += _blocks_text(api, block["id"], depth + (kind not in ("column_list", "column", "table", "synced_block")), budget)
    return lines


def page_text(api, page: dict) -> str:
    parts = [_properties_text(page), "\n".join(_blocks_text(api, page["id"], 0, [MAX_BLOCKS]))]
    return "\n\n".join(p for p in parts if p.strip())


# ---------- sync ----------

def collect(api, stats: SyncStats, teams: dict[str, int], roles: dict[str, str]) -> Iterator[ExternalDoc]:
    sections = parse_access(settings.notion_access, stats)
    acls = {sid: resolve_acl(s["audiences"], teams, roles, stats) if s["audiences"] else None for sid, s in sections.items()}
    pages = {norm_id(p["id"]): p for p in api.search_pages() if not (p.get("archived") or p.get("in_trash"))}
    parent_cache: dict[str, dict | None] = {}

    def parent_of(kind: str, raw_id: str) -> dict | None:
        """Parent pointer of a database or block (pages come from the search results)."""
        key = norm_id(raw_id)
        if key not in parent_cache:
            try:
                parent_cache[key] = (api.database(raw_id) if kind == "database" else api.block(raw_id)).get("parent")
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in (400, 403, 404):
                    raise
                parent_cache[key] = None  # not shared with the integration: the chain ends here
        return parent_cache[key]

    def section_for(page_id: str) -> str | None:
        """Nearest declared section at or above this page."""
        if page_id in sections:
            return page_id
        parent = pages[page_id].get("parent") or {}
        for _ in range(50):
            if "database_id" in parent:  # also present when the parent is a data source
                node, nxt = norm_id(parent["database_id"]), ("database", parent["database_id"])
            elif parent.get("type") == "page_id":
                node, nxt = norm_id(parent["page_id"]), None
            elif parent.get("type") == "block_id":
                node, nxt = norm_id(parent["block_id"]), ("block", parent["block_id"])
            else:
                return None  # workspace top level, or something unknown
            if node in sections:
                return node
            if nxt is not None:
                parent = parent_of(*nxt) or {}
            elif node in pages:
                parent = pages[node].get("parent") or {}
            else:
                return None
        return None

    unmapped = 0
    for page_id, page in pages.items():
        section = section_for(page_id)
        if section is None:
            unmapped += 1
            continue
        acl = acls[section]
        if acl is None:
            stats.skip(f"{page_title(page)}: its section's access rule in CB_NOTION_ACCESS is not valid")
            continue
        yield ExternalDoc(
            external_id=f"notion:{page_id}",
            title=page_title(page),
            url=page.get("url", ""),
            acl=acl,
            version=page.get("last_edited_time", ""),
            load_body=lambda page=page: page_text(api, page),
            classification=sections[section]["classification"],
        )
    if unmapped:
        stats.note(
            f"{unmapped} Notion page(s) are shared with the integration but are not under any section in "
            "CB_NOTION_ACCESS, so they were not indexed"
        )
    if not sections:
        stats.note("CB_NOTION_ACCESS is empty: nothing from Notion is indexed until you declare who may read each section")


def configured() -> bool:
    return bool(settings.notion_token)


def make_api() -> NotionAPI:
    return NotionAPI(settings.notion_token, settings.notion_version)
