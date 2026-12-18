"""ServiceNow connector: resolved incidents (the ticket history) and published knowledge articles.

Auth: CB_SERVICENOW_URL (https://<instance>.service-now.com) with either a user name and
password (CB_SERVICENOW_USERNAME / CB_SERVICENOW_PASSWORD) or an inbound REST API key
(CB_SERVICENOW_API_KEY, sent as x-sn-apikey). Everything is read through the Table API.

ServiceNow decides access with rules and scripts that cannot be asked "what can this OTHER
person see?", so this connector rebuilds the parts it can read and drops what it cannot:

Knowledge articles (kb_knowledge, published and still valid)
  knowledge base has "Can Read" user criteria   -> people those criteria name directly, through a group, or through a role
  ... and "Cannot Read" criteria                -> those people are taken out
  article has its own Can / Cannot Read         -> applied on top (never adds anyone the knowledge base excludes)
  criteria by company, department, location
    or script                                   -> Can Read: grants nobody.  Cannot Read: the article is not indexed at all
  knowledge base with NO read criteria          -> not indexed, unless listed in CB_SERVICENOW_OPEN_KNOWLEDGE_BASES,
                                                   in which case every active ServiceNow user with a matching email reads it
Incidents (state Resolved or Closed only)
  CB_SERVICENOW_INCIDENT_ACCESS=everyone (default) -> everyone at the company, but only a reduced text: short description,
                                                      category and the resolution. No description, no people.
  CB_SERVICENOW_INCIDENT_ACCESS=mirror             -> the caller, whoever opened it, the assignee, the watch list, and holders
                                                      of CB_SERVICENOW_INCIDENT_ROLES (default itil); the full text
  Work notes and comments are never read.

People are matched by email to ACTIVE ServiceNow users. No match, or two active users with
the same email: that person reads nothing from ServiceNow.
"""
from __future__ import annotations

import html
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "servicenow"
PAGE = 500
BATCH = 50  # values per IN (...) clause, to keep URLs short
RESOLVED_STATES = "6,7"  # Resolved, Closed
UNREADABLE_PARTS = ("company", "department", "location")  # criteria parts this connector cannot resolve to people


class ServiceNowAPI:
    """Thin wrapper over the ServiceNow Table API."""

    def __init__(self, base_url: str, username: str = "", password: str = "", api_key: str = "", transport=None):
        self.site = base_url.rstrip("/")
        headers = {"Accept": "application/json"}
        if api_key:
            headers["x-sn-apikey"] = api_key
        self._http = httpx.Client(timeout=60, headers=headers, auth=None if api_key else (username, password), transport=transport)

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        for attempt in range(6):
            r = self._http.request(method, self.site + path, **kwargs)
            if r.status_code in (429, 502, 503) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r
        raise RuntimeError("unreachable")

    def rows(self, table: str, query: str, fields: list[str]) -> Iterator[dict]:
        """Every row matching an encoded query. Raw values: a reference field is the sys_id it points at."""
        offset = 0
        while True:
            r = self._request("GET", f"/api/now/table/{table}", params={
                "sysparm_query": (query + "^" if query else "") + "ORDERBYsys_id", "sysparm_fields": ",".join(fields),
                "sysparm_limit": PAGE, "sysparm_offset": offset, "sysparm_display_value": "false", "sysparm_exclude_reference_link": "true"})
            page = r.json().get("result", [])
            yield from page
            offset += PAGE
            # ServiceNow drops rows the account may not read AFTER cutting the page, so a short page is not the end.
            total = r.headers.get("X-Total-Count")
            if (offset >= int(total)) if total and total.isdigit() else not page:
                return

    def record(self, table: str, sys_id: str, fields: list[str]) -> dict:
        r = self._request("GET", f"/api/now/table/{table}/{sys_id}", params={
            "sysparm_fields": ",".join(fields), "sysparm_display_value": "false", "sysparm_exclude_reference_link": "true"})
        return r.json().get("result", {})

    def create(self, table: str, record: dict) -> dict:
        r = self._request("POST", f"/api/now/table/{table}", json=record, params={"sysparm_fields": "sys_id,number", "sysparm_exclude_reference_link": "true"})
        return r.json().get("result", {})


def _in(api, table: str, field: str, values, fields: list[str], extra: str = "") -> Iterator[dict]:
    values = sorted({v for v in values if v and "," not in v and "^" not in v})
    for start in range(0, len(values), BATCH):
        yield from api.rows(table, f"{field}IN{','.join(values[start:start + BATCH])}" + (f"^{extra}" if extra else ""), fields)


def _ids(value) -> list[str]:
    """A list field (watch list, user criteria) is a comma-separated string of sys_ids."""
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def _true(value) -> bool:
    return str(value).lower() in ("true", "1")


# ---------- people ----------

def match_people(api, emails: list[str], stats: SyncStats) -> dict[str, str]:
    """sys_id -> email, for our people who have exactly one active ServiceNow user with their email."""
    wanted = {e.lower() for e in emails}
    found: dict[str, set[str]] = {}
    for row in _in(api, "sys_user", "email", wanted, ["sys_id", "email", "active"], "active=true"):
        email = str(row.get("email") or "").lower()
        if email in wanted and _true(row.get("active", "true")) and row.get("sys_id"):  # only trust what we asked about
            found.setdefault(email, set()).add(row["sys_id"])
    twice = sorted(e for e, ids in found.items() if len(ids) > 1)
    if twice:
        stats.note(f"{len(twice)} email address(es) belong to more than one active ServiceNow user; those people see nothing from ServiceNow")
    missing = len(wanted) - len(found)
    if missing:
        stats.note(f"{missing} Company Brain user(s) have no active ServiceNow user with a matching email; they see nothing from ServiceNow")
    return {next(iter(ids)): e for e, ids in found.items() if len(ids) == 1}


# ---------- content ----------

class _Text(HTMLParser):
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "table", "ul", "ol", "blockquote", "pre"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self._hidden += 1
        elif tag == "li":
            self.out.append("\n- ")
        elif tag in self.BLOCK:
            self.out.append("\n")
        elif tag in ("td", "th"):
            self.out.append(" | ")

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self._hidden = max(0, self._hidden - 1)
        elif tag in self.BLOCK:
            self.out.append("\n")

    def handle_data(self, data):
        if not self._hidden:
            self.out.append(data)


def html_to_text(markup: str) -> str:
    parser = _Text()
    parser.feed(markup or "")
    parser.close()
    text = html.unescape("".join(parser.out)).replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"^ \| ", "", text, flags=re.M)
    return re.sub(r"\n\s*\n+", "\n\n", text).strip()


def incident_text(row: dict, reduced: bool) -> str:
    facts = [("Category", " / ".join(x for x in (row.get("category"), row.get("subcategory")) if x)), ("Close code", row.get("close_code"))]
    if not reduced:
        facts += [("Configuration item", row.get("cmdb_ci.name")), ("Assignment group", row.get("assignment_group.name"))]
    parts = [f"Problem: {row.get('short_description') or ''}", "\n".join(f"{k}: {v}" for k, v in facts if v)]
    if not reduced and row.get("description"):
        parts.append(f"Description:\n{row['description']}")
    if row.get("close_notes"):
        parts.append(f"Resolution:\n{row['close_notes']}")
    return "\n\n".join(p for p in parts if p.strip())


# ---------- incidents ----------

INCIDENT_FIELDS = ["sys_id", "number", "short_description", "description", "category", "subcategory", "cmdb_ci.name", "assignment_group.name",
                   "close_code", "close_notes", "state", "caller_id", "opened_by", "assigned_to", "watch_list", "sys_updated_on"]


def incidents(api, stats: SyncStats, people: dict[str, str], now: datetime) -> Iterator[ExternalDoc]:
    everyone = settings.servicenow_incident_access == "everyone"
    role_holders: set[str] = set()
    if not everyone and settings.servicenow_incident_roles:
        try:
            for row in _in(api, "sys_user_has_role", "user", people, ["user", "role.name"], "role.nameIN" + ",".join(settings.servicenow_incident_roles)):
                if str(row.get("role.name") or "").lower() in settings.servicenow_incident_roles and row.get("user") in people:
                    role_holders.add(people[row["user"]])
        except httpx.HTTPStatusError:
            stats.note("ServiceNow would not say who holds the incident roles, so only the people on each incident can read it")
    since = (now - timedelta(days=settings.servicenow_lookback_days)).strftime("%Y-%m-%d %H:%M:%S")
    query = f"stateIN{RESOLVED_STATES}^sys_updated_on>={since}" + (f"^{settings.servicenow_incident_query}" if settings.servicenow_incident_query else "")
    hidden = 0
    for row in api.rows("incident", query, INCIDENT_FIELDS):
        if str(row.get("state")) not in RESOLVED_STATES.split(",") or not row.get("sys_id"):
            continue
        if everyone:
            if not str(row.get("close_notes") or "").strip():
                continue  # nothing to learn from it
            acl = [("everyone", "")]
        else:
            on_it = [row.get("caller_id"), row.get("opened_by"), row.get("assigned_to"), *_ids(row.get("watch_list"))]
            readers = {people[x] for x in on_it if x in people} | role_holders
            if not readers:
                hidden += 1
                continue
            acl = [("email", e) for e in sorted(readers)]
        number = row.get("number") or row["sys_id"]
        yield ExternalDoc(
            external_id=f"servicenow:incident:{row['sys_id']}",
            title=f"{number}: {row.get('short_description') or 'Untitled'}",
            url=f"{api.site}/incident.do?sys_id={row['sys_id']}",
            acl=acl,
            version=f"{row.get('sys_updated_on', '')}:{'reduced' if everyone else 'full'}",
            load_body=lambda r=row: incident_text(r, reduced=everyone),
            classification=settings.servicenow_classification,
            # The reduced form shared with everyone carries no people, so it records no assignee either.
            assignees=() if everyone else tuple(e for e in [people.get(row.get("assigned_to"))] if e),
            status="Resolved",
            updated=str(row.get("sys_updated_on") or ""),
        )
    if hidden:
        stats.note(f"{hidden} ServiceNow incident(s) were not indexed because nobody with a Company Brain account may read them")


# ---------- knowledge ----------

class Criteria:
    """User criteria, resolved to our people as far as this connector can read them."""

    def __init__(self, api, criteria_ids: set[str], people: dict[str, str]):
        self.rows = {r["sys_id"]: r for r in _in(api, "user_criteria", "sys_id", criteria_ids,
                                                 ["sys_id", "active", "match_all", "user", "group", "role", "advanced", *UNREADABLE_PARTS])}
        groups = {g for r in self.rows.values() for g in _ids(r.get("group"))}
        roles = {x for r in self.rows.values() for x in _ids(r.get("role"))}
        self.in_group: dict[str, set[str]] = {}
        for m in _in(api, "sys_user_grmember", "group", groups, ["group", "user"]):
            if m.get("group") in groups and m.get("user") in people:
                self.in_group.setdefault(m["group"], set()).add(people[m["user"]])
        self.has_role: dict[str, set[str]] = {}
        for m in _in(api, "sys_user_has_role", "role", roles, ["role", "user"]):
            if m.get("role") in roles and m.get("user") in people:
                self.has_role.setdefault(m["role"], set()).add(people[m["user"]])
        self.people = people

    def _parts(self, row: dict) -> tuple[list[set[str]], bool]:
        """(one set of people per part we can read, whether every part was readable)."""
        parts = []
        if _ids(row.get("user")):
            parts.append({self.people[u] for u in _ids(row["user"]) if u in self.people})
        if _ids(row.get("group")):
            parts.append(set().union(*(self.in_group.get(g, set()) for g in _ids(row["group"]))))
        if _ids(row.get("role")):
            parts.append(set().union(*(self.has_role.get(x, set()) for x in _ids(row["role"]))))
        return parts, not (_true(row.get("advanced")) or any(_ids(row.get(f)) for f in UNREADABLE_PARTS))

    def allowed(self, criteria_ids: list[str]) -> set[str]:
        """People these Can Read criteria certainly include. Anything unreadable grants nobody."""
        out: set[str] = set()
        for cid in criteria_ids:
            row = self.rows.get(cid)
            if row is None or not _true(row.get("active", "true")):
                continue
            parts, complete = self._parts(row)
            if _true(row.get("match_all")):
                out |= set.intersection(*parts) if parts and complete else set()
            else:
                out |= set().union(*parts)
        return out

    def denied(self, criteria_ids: list[str]) -> set[str] | None:
        """People these Cannot Read criteria may exclude; None when we cannot tell who, so nobody may read."""
        out: set[str] = set()
        for cid in criteria_ids:
            row = self.rows.get(cid)
            if row is None:
                return None
            if not _true(row.get("active", "true")):
                continue
            parts, complete = self._parts(row)
            if not complete:
                return None
            out |= set().union(*parts)  # for "match all" this takes out more people than ServiceNow would, never fewer
        return out


def knowledge(api, stats: SyncStats, people: dict[str, str], now: datetime) -> Iterator[ExternalDoc]:
    bases = {b["sys_id"]: str(b.get("title") or "") for b in api.rows("kb_knowledge_base", "active=true", ["sys_id", "title"]) if b.get("sys_id")}
    if settings.servicenow_knowledge_bases:
        bases = {i: t for i, t in bases.items() if t.lower() in settings.servicenow_knowledge_bases}
        if not bases:
            stats.note("No ServiceNow knowledge base matches CB_SERVICENOW_KNOWLEDGE_BASES")
    can: dict[str, list[str]] = {b: [] for b in bases}
    cannot: dict[str, list[str]] = {b: [] for b in bases}
    for table, into in (("kb_uc_can_read_mtom", can), ("kb_uc_cannot_read_mtom", cannot)):
        for row in _in(api, table, "kb_knowledge_base", bases, ["kb_knowledge_base", "user_criteria"]):
            if row.get("kb_knowledge_base") in into and row.get("user_criteria"):
                into[row["kb_knowledge_base"]].append(row["user_criteria"])
    articles = [a for a in _in(api, "kb_knowledge", "kb_knowledge_base", bases, ["sys_id", "number", "short_description", "kb_knowledge_base", "valid_to",
                "sys_updated_on", "workflow_state", "active", "can_read_user_criteria", "cannot_read_user_criteria"], "workflow_state=published^active=true")
                if a.get("kb_knowledge_base") in bases and a.get("workflow_state", "published") == "published" and _true(a.get("active", "true")) and a.get("sys_id")]
    wanted = {c for ids in (*can.values(), *cannot.values()) for c in ids}
    wanted |= {c for a in articles for f in ("can_read_user_criteria", "cannot_read_user_criteria") for c in _ids(a.get(f))}
    criteria = Criteria(api, wanted, people)

    base_readers: dict[str, set[str]] = {}
    for base, title in sorted(bases.items(), key=lambda b: b[1]):
        if can[base]:
            readers = criteria.allowed(can[base])
        elif title.lower() in settings.servicenow_open_knowledge_bases:
            readers = set(people.values())
        else:
            stats.note(f"Knowledge base '{title}' has no Can Read criteria this account can see, so it was not indexed. "
                       "If everyone may read it, add it to CB_SERVICENOW_OPEN_KNOWLEDGE_BASES.")
            continue
        denied = criteria.denied(cannot[base])
        if denied is None:
            stats.note(f"Knowledge base '{title}' has a Cannot Read rule this connector cannot work out (company, department, location or script), so it was not indexed")
            continue
        base_readers[base] = readers - denied

    today, hidden, unclear = now.strftime("%Y-%m-%d"), 0, 0
    for a in sorted(articles, key=lambda a: a["sys_id"]):
        if a["kb_knowledge_base"] not in base_readers or (a.get("valid_to") and str(a["valid_to"])[:10] < today):
            continue
        readers = set(base_readers[a["kb_knowledge_base"]])
        if _ids(a.get("can_read_user_criteria")):
            readers &= criteria.allowed(_ids(a["can_read_user_criteria"]))
        denied = criteria.denied(_ids(a.get("cannot_read_user_criteria")))
        if denied is None:
            unclear += 1
            continue
        readers -= denied
        if not readers:
            hidden += 1
            continue
        number = a.get("number") or a["sys_id"]
        yield ExternalDoc(
            external_id=f"servicenow:kb:{a['sys_id']}",
            title=f"{number}: {a.get('short_description') or 'Untitled'}",
            url=f"{api.site}/kb_view.do?sysparm_article={number}",
            acl=[("email", e) for e in sorted(readers)],
            version=str(a.get("sys_updated_on", "")),
            load_body=lambda i=a["sys_id"]: article_text(api.record("kb_knowledge", i, ["text", "wiki"])),
            classification=settings.servicenow_classification,
        )
    if unclear:
        stats.note(f"{unclear} knowledge article(s) have a Cannot Read rule this connector cannot work out, so they were not indexed")
    if hidden:
        stats.note(f"{hidden} knowledge article(s) were not indexed because nobody with a Company Brain account may read them")


def article_text(record: dict) -> str:
    return html_to_text(record.get("text") or "") or str(record.get("wiki") or "").strip()


# ---------- sync ----------

def collect(api, stats: SyncStats, user_emails: list[str], now: datetime | None = None) -> Iterator[ExternalDoc]:
    now = now or datetime.now(timezone.utc)
    people = match_people(api, user_emails, stats)
    if "incidents" in settings.servicenow_sources:
        yield from incidents(api, stats, people, now)
    if "knowledge" in settings.servicenow_sources:
        yield from knowledge(api, stats, people, now)


# ---------- creating an incident (see app/actions.py) ----------

def create_incident(api, group_name: str, title: str, body: str, requester_email: str = "") -> tuple[str, str]:
    """Create an incident assigned to the named group, with the requester as caller when they have a ServiceNow user."""
    wanted = group_name.strip().lower()
    groups = [g for g in api.rows("sys_user_group", f"active=true^nameLIKE{wanted}", ["sys_id", "name"]) if str(g.get("name") or "").lower() == wanted]
    if len(groups) != 1:
        raise RuntimeError(f"ServiceNow has {'no' if not groups else 'more than one'} active group named {group_name!r}")
    record = {"short_description": title, "description": body, "assignment_group": groups[0]["sys_id"], "contact_type": "self-service"}
    caller = [sys_id for sys_id, email in match_people(api, [requester_email], SyncStats()).items()] if requester_email else []
    if caller:
        record["caller_id"] = caller[0]
    created = api.create("incident", record)
    if not created.get("sys_id"):
        raise RuntimeError("ServiceNow did not create the incident")
    return f"{api.site}/incident.do?sys_id={created['sys_id']}", created.get("number") or created["sys_id"]


def configured() -> bool:
    return bool(settings.servicenow_url and (settings.servicenow_api_key or (settings.servicenow_username and settings.servicenow_password)))


def make_api() -> ServiceNowAPI:
    return ServiceNowAPI(settings.servicenow_url, settings.servicenow_username, settings.servicenow_password, settings.servicenow_api_key)
