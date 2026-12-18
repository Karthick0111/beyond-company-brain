"""Email connector: the mailboxes you name, and nothing else. Microsoft 365 or Gmail.

Email is the most personal source here, so this connector never crawls "all mailboxes".
CB_EMAIL_MAILBOXES lists each mailbox to index, optionally with an audience:

    CB_EMAIL_MAILBOXES=it-help@acme.com=team:it; announce@acme.com=everyone; ceo-office@acme.com

Who can find a message (one document per message, per mailbox):
  people in its From, To or Cc who have a Company Brain account   -> yes: they sent or received it
  the mailbox's own address, if it is a person's                   -> yes: it is in their mailbox
  the audience declared for that mailbox (team:, role:, email:,
    everyone)                                                      -> yes: you said so
  distribution lists and groups in To or Cc                        -> not expanded: grants nobody
  Bcc                                                              -> not read
  nobody from the above                                            -> not indexed

Never indexed: drafts, junk, deleted items, anything marked Private, Personal or Confidential
by its sender, and attachments.

Auth
  CB_EMAIL_PROVIDER=microsoft  an Entra app (CB_EMAIL_TENANT_ID / CLIENT_ID / CLIENT_SECRET) with the Mail.Read
                               application permission. Restrict it to the named mailboxes in Exchange
                               (application access policy / RBAC for Applications): by default that permission
                               can read every mailbox in the tenant, and this connector only promises not to ask.
  CB_EMAIL_PROVIDER=google     a service account (CB_EMAIL_SERVICE_ACCOUNT_FILE) with domain-wide delegation for
                               https://www.googleapis.com/auth/gmail.readonly, impersonating each named mailbox.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses
from typing import Iterator
from urllib.parse import quote

import httpx
import jwt

from ..config import settings
from .base import ExternalDoc, SyncStats
from .servicenow import html_to_text

NAME = "email"
GRAPH = "https://graph.microsoft.com/v1.0"
GMAIL = "https://gmail.googleapis.com/gmail/v1"
GMAIL_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
SKIPPED_FOLDERS = ("drafts", "deleteditems", "junkemail")
SKIPPED_LABELS = {"DRAFT", "SPAM", "TRASH", "CHAT"}
PRIVATE = {"private", "personal", "confidential", "company-confidential"}


def _retrying(http: httpx.Client, url: str, headers: dict, params: dict | None = None) -> dict:
    for attempt in range(6):
        r = http.get(url, params=params, headers=headers)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
            time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("unreachable")


# ---------- Microsoft 365 ----------

def graph_message(m: dict) -> dict:
    """A Microsoft Graph message, in the shape collect() works with."""
    def addr(x) -> str:
        return str(((x or {}).get("emailAddress") or {}).get("address") or "").lower()
    return {"id": m["id"], "subject": m.get("subject") or "", "from": addr(m.get("from")), "to": [addr(x) for x in m.get("toRecipients") or []],
            "cc": [addr(x) for x in m.get("ccRecipients") or []], "date": (m.get("sentDateTime") or m.get("receivedDateTime") or "")[:19],
            "sensitivity": str(m.get("sensitivity") or "normal").lower()}


class GraphMail:
    """Microsoft Graph with the client-credentials flow."""

    def __init__(self, tenant: str, client_id: str, client_secret: str):
        self._tenant, self._client_id, self._secret = tenant, client_id, client_secret
        self._http = httpx.Client(timeout=60)
        self._token, self._expires = "", 0.0

    def _auth(self) -> dict:
        if time.time() > self._expires - 120:
            r = self._http.post(f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token", data={
                "grant_type": "client_credentials", "client_id": self._client_id, "client_secret": self._secret, "scope": "https://graph.microsoft.com/.default"})
            r.raise_for_status()
            data = r.json()
            self._token, self._expires = data["access_token"], time.time() + int(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def messages(self, mailbox: str, since: datetime) -> Iterator[dict]:
        base = f"{GRAPH}/users/{quote(mailbox)}"
        # If a folder to leave out cannot be identified, this raises and the mailbox is not indexed.
        skipped = {_retrying(self._http, f"{base}/mailFolders/{name}", self._auth(), {"$select": "id"})["id"] for name in SKIPPED_FOLDERS}
        data = _retrying(self._http, f"{base}/messages", self._auth(), {
            "$select": "id,subject,from,toRecipients,ccRecipients,sentDateTime,receivedDateTime,isDraft,sensitivity,parentFolderId",
            "$filter": f"receivedDateTime ge {since.strftime('%Y-%m-%dT%H:%M:%SZ')}", "$orderby": "receivedDateTime desc", "$top": "100"})
        while True:
            for m in data.get("value", []):
                if not m.get("isDraft") and m.get("parentFolderId") not in skipped:
                    yield graph_message(m)
            if not data.get("@odata.nextLink"):
                return
            data = _retrying(self._http, data["@odata.nextLink"], self._auth())

    def body(self, mailbox: str, message_id: str) -> str:
        data = _retrying(self._http, f"{GRAPH}/users/{quote(mailbox)}/messages/{quote(message_id, safe='')}",
                         {**self._auth(), "Prefer": 'outlook.body-content-type="text"'}, {"$select": "body"})
        body = data.get("body") or {}
        return html_to_text(body.get("content") or "") if str(body.get("contentType")).lower() == "html" else str(body.get("content") or "")


# ---------- Gmail ----------

def gmail_message(m: dict) -> dict | None:
    """A Gmail message (metadata format), in the shape collect() works with. None if it must not be indexed."""
    if SKIPPED_LABELS & set(m.get("labelIds") or []):
        return None
    headers = {h["name"].lower(): h.get("value", "") for h in (m.get("payload") or {}).get("headers", [])}
    def addrs(name: str) -> list[str]:
        return [a.lower() for _, a in getaddresses([headers.get(name, "")]) if "@" in a]
    sent = datetime.fromtimestamp(int(m.get("internalDate", 0)) / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return {"id": m["id"], "subject": headers.get("subject", ""), "from": (addrs("from") or [""])[0], "to": addrs("to"), "cc": addrs("cc"),
            "date": sent, "sensitivity": headers.get("sensitivity", "normal").strip().lower() or "normal"}


def gmail_body(payload: dict) -> str:
    """Text of a Gmail message: the plain-text part if there is one, else the HTML part. Attachments are ignored."""
    found: dict[str, str] = {}

    def walk(part: dict) -> None:
        mime, data = part.get("mimeType", ""), (part.get("body") or {}).get("data")
        if data and not part.get("filename") and mime in ("text/plain", "text/html") and mime not in found:
            found[mime] = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8", "replace")
        for child in part.get("parts") or []:
            walk(child)

    walk(payload or {})
    return found["text/plain"].strip() if found.get("text/plain", "").strip() else html_to_text(found.get("text/html", ""))


class GmailAPI:
    """Gmail API through a service account with domain-wide delegation, acting as each named mailbox in turn."""

    def __init__(self, service_account_file: str):
        with open(service_account_file) as f:
            self._sa = json.load(f)
        self._http = httpx.Client(timeout=60)
        self._tokens: dict[str, tuple[str, float]] = {}

    def _auth(self, mailbox: str) -> dict:
        token, expires = self._tokens.get(mailbox, ("", 0.0))
        if time.time() > expires - 60:
            now = int(time.time())
            assertion = jwt.encode({"iss": self._sa["client_email"], "sub": mailbox, "scope": GMAIL_SCOPE, "aud": self._sa["token_uri"],
                                    "iat": now, "exp": now + 3600}, self._sa["private_key"], algorithm="RS256")
            r = self._http.post(self._sa["token_uri"], data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
            r.raise_for_status()
            data = r.json()
            token, expires = data["access_token"], time.time() + int(data.get("expires_in", 3600))
            self._tokens[mailbox] = (token, expires)
        return {"Authorization": f"Bearer {token}"}

    def messages(self, mailbox: str, since: datetime) -> Iterator[dict]:
        base, page = f"{GMAIL}/users/{quote(mailbox)}/messages", None
        while True:
            params = {"q": f"after:{int(since.timestamp())} -in:draft -in:chats", "maxResults": "500", **({"pageToken": page} if page else {})}
            data = _retrying(self._http, base, self._auth(mailbox), params)  # spam and trash are left out unless asked for
            for ref in data.get("messages", []):
                meta = _retrying(self._http, f"{base}/{ref['id']}", self._auth(mailbox),
                                 {"format": "metadata", "metadataHeaders": ["From", "To", "Cc", "Subject", "Sensitivity"]})
                message = gmail_message(meta)
                if message:
                    yield message
            page = data.get("nextPageToken")
            if not page:
                return

    def body(self, mailbox: str, message_id: str) -> str:
        return gmail_body(_retrying(self._http, f"{GMAIL}/users/{quote(mailbox)}/messages/{message_id}", self._auth(mailbox), {"format": "full"}).get("payload"))


# ---------- sync ----------

def parse_mailboxes(raw: str, teams: dict[str, int], roles: dict[str, str], stats: SyncStats) -> dict[str, list[tuple[str, str]]]:
    """CB_EMAIL_MAILBOXES -> {mailbox address: extra ACL entries}. A mailbox whose audience is not understood is left out."""
    out: dict[str, list[tuple[str, str]]] = {}
    for entry in filter(None, (e.strip() for e in raw.replace("\n", ";").split(";"))):
        address, _, audience = entry.partition("=")
        address, acl, bad = address.strip().lower(), [], False
        if address.count("@") != 1 or " " in address:
            stats.note(f"CB_EMAIL_MAILBOXES: {entry[:60]!r} is not a mailbox address; entry ignored")
            continue
        for item in filter(None, (a.strip() for a in audience.split(","))):
            kind, _, name = item.partition(":")
            kind, name = kind.strip().lower(), name.strip().lower()
            if kind == "everyone" and not name:
                acl.append(("everyone", ""))
            elif kind == "team" and name in teams:
                acl.append(("team", str(teams[name])))
            elif kind == "role" and name in roles:
                acl.append(("role", roles[name]))
            elif kind == "email" and "@" in name:
                acl.append(("email", name))
            else:
                bad = True
                stats.note(f"CB_EMAIL_MAILBOXES: did not understand {item!r} for {address}; that mailbox is not indexed")
        if not bad:
            out[address] = acl
    return out


def message_text(m: dict, body: str) -> str:
    head = [("From", m["from"]), ("To", ", ".join(m["to"])), ("Cc", ", ".join(m["cc"])), ("Date", m["date"].replace("T", " "))]
    return "\n".join(f"{k}: {v}" for k, v in head if v) + "\n\n" + body.strip()


def collect(api, stats: SyncStats, teams: dict[str, int], roles: dict[str, str], user_emails: list[str], now: datetime | None = None) -> Iterator[ExternalDoc]:
    since = (now or datetime.now(timezone.utc)) - timedelta(days=settings.email_lookback_days)
    users = {e.lower() for e in user_emails}
    mailboxes = parse_mailboxes(settings.email_mailboxes, teams, roles, stats)
    if not mailboxes:
        stats.note("No mailbox in CB_EMAIL_MAILBOXES could be used, so no email is indexed")
    private = hidden = 0
    for mailbox, audience in sorted(mailboxes.items()):
        count = 0
        try:
            for m in api.messages(mailbox, since):
                if count >= settings.email_max_messages:
                    stats.note(f"{mailbox}: only the newest {count} messages are indexed (CB_EMAIL_MAX_MESSAGES)")
                    break
                if m["sensitivity"] in PRIVATE:
                    private += 1
                    continue
                people = ({m["from"], *m["to"], *m["cc"], mailbox} & users)
                acl = list(dict.fromkeys([*audience, *(("email", e) for e in sorted(people))]))
                if not acl:
                    hidden += 1
                    continue
                count += 1
                key = hashlib.sha256(f"{mailbox}:{m['id']}".encode()).hexdigest()[:40]
                yield ExternalDoc(
                    external_id=f"email:{key}",
                    title=m["subject"].strip() or "(no subject)",
                    url="",  # a link into a mailbox opens only for that mailbox's owner
                    acl=acl,
                    updated=m["date"], authors=tuple(e for e in [str(m["from"]).lower()] if e in users),
                    version="1",  # a sent or received message does not change; who may read it is re-checked on every sync anyway
                    load_body=lambda mb=mailbox, msg=m: message_text(msg, api.body(mb, msg["id"])),
                    classification=settings.email_classification,
                )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code not in (400, 401, 403, 404):
                raise  # a passing fault: fail the sync so nothing is removed
            stats.note(f"{mailbox} could not be read ({exc.response.status_code}); its messages are not indexed")
    if private:
        stats.note(f"{private} message(s) marked private, personal or confidential by their sender were left out")
    if hidden:
        stats.note(f"{hidden} message(s) were not indexed because nobody with a Company Brain account sent or received them and the mailbox has no audience")


def configured() -> bool:
    if not settings.email_mailboxes.strip():
        return False
    if settings.email_provider == "microsoft":
        return bool(settings.email_tenant_id and settings.email_client_id and settings.email_client_secret)
    return settings.email_provider == "google" and bool(settings.email_service_account_file)


def make_api():
    if settings.email_provider == "microsoft":
        return GraphMail(settings.email_tenant_id, settings.email_client_id, settings.email_client_secret)
    return GmailAPI(settings.email_service_account_file)
