"""Microsoft Teams connector (channel conversations; never chats, meetings or files).

Auth: a Microsoft Entra app registration with APPLICATION permissions, admin
consented: Team.ReadBasic.All, Channel.ReadBasic.All, TeamMember.Read.All,
ChannelMember.Read.All, ChannelMessage.Read.All. Configure CB_MSTEAMS_TENANT_ID,
CB_MSTEAMS_CLIENT_ID and CB_MSTEAMS_CLIENT_SECRET.

Who can read a channel's conversation, as in Teams:
  standard channel -> the members of its team
  private channel  -> the members of that channel only
  shared channel   -> everyone the channel is shared with (direct members and members of teams it is shared with)
  1:1 chats, group chats, meeting chats -> never indexed
A "public" team is still members-only here: in Teams you must join it to read it.
People are matched by the email on their Microsoft account. A channel whose
members cannot be read is skipped.

Each channel becomes one document per day for the last CB_MSTEAMS_LOOKBACK_DAYS
days (replies are kept under the message they answer); older days roll off.
"""
from __future__ import annotations

import hashlib
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats
from .confluence import storage_to_text

NAME = "msteams"
GRAPH = "https://graph.microsoft.com/v1.0"
MAX_MESSAGES_PER_CHANNEL = 5000


class TeamsAPI:
    """Thin wrapper over Microsoft Graph, using the client-credentials flow."""

    def __init__(self, tenant: str, client_id: str, client_secret: str):
        self._tenant, self._client_id, self._secret = tenant, client_id, client_secret
        self._http = httpx.Client(timeout=60)
        self._token, self._expires = "", 0.0

    def _auth(self) -> dict:
        if time.time() > self._expires - 120:
            r = self._http.post(
                f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
                data={"grant_type": "client_credentials", "client_id": self._client_id, "client_secret": self._secret,
                      "scope": "https://graph.microsoft.com/.default"},
            )
            r.raise_for_status()
            data = r.json()
            self._token, self._expires = data["access_token"], time.time() + int(data.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    def _get(self, url: str, params: dict | None = None) -> dict:
        for attempt in range(6):
            r = self._http.get(url, params=params, headers=self._auth())
            if r.status_code in (429, 502, 503, 504) and attempt < 5:
                time.sleep(min(float(r.headers.get("Retry-After", 2**attempt)), 60))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError("unreachable")

    def _paged(self, path: str, params: dict | None = None) -> Iterator[dict]:
        data = self._get(GRAPH + path, params)
        while True:
            yield from data.get("value", [])
            nxt = data.get("@odata.nextLink")
            if not nxt:
                return
            data = self._get(nxt)

    def teams(self) -> Iterator[dict]:
        return self._paged("/teams", {"$select": "id,displayName"})

    def channels(self, team_id: str) -> Iterator[dict]:
        """Channels hosted in this team (channels shared in from other teams belong to their host)."""
        return self._paged(f"/teams/{team_id}/channels")

    def team_members(self, team_id: str) -> Iterator[dict]:
        return self._paged(f"/teams/{team_id}/members")

    def channel_members(self, team_id: str, channel_id: str, everyone: bool = False) -> Iterator[dict]:
        """everyone=True also returns people who have access through a team the channel is shared with."""
        return self._paged(f"/teams/{team_id}/channels/{channel_id}/{'allMembers' if everyone else 'members'}")

    def messages(self, team_id: str, channel_id: str, since: datetime) -> Iterator[dict]:
        """Top-level messages, newest activity first; stops once a whole page is older than `since`."""
        cutoff = since.strftime("%Y-%m-%dT%H:%M:%SZ")
        data = self._get(f"{GRAPH}/teams/{team_id}/channels/{channel_id}/messages", {"$top": 50})
        while True:
            page = data.get("value", [])
            yield from page
            nxt = data.get("@odata.nextLink")
            if not nxt or (page and all((m.get("lastModifiedDateTime") or "") < cutoff for m in page)):
                return
            data = self._get(nxt)

    def replies(self, team_id: str, channel_id: str, message_id: str) -> Iterator[dict]:
        return self._paged(f"/teams/{team_id}/channels/{channel_id}/messages/{message_id}/replies", {"$top": 50})


def _emails(members) -> set[str]:
    return {m["email"].lower() for m in members if m.get("email")}


def _line(msg: dict, indent: str = "") -> str | None:
    if msg.get("messageType", "message") != "message" or msg.get("deletedDateTime"):
        return None  # system events ("X added Y") and deleted messages
    body = msg.get("body") or {}
    content = body.get("content") or ""
    text = storage_to_text(content) if body.get("contentType") == "html" else content.strip()
    subject = (msg.get("subject") or "").strip()
    if subject:
        text = f"{subject}: {text}" if text else subject
    if not text:
        return None
    who = ((msg.get("from") or {}).get("user") or {}).get("displayName") or ((msg.get("from") or {}).get("application") or {}).get("displayName") or "Someone"
    stamp = (msg.get("createdDateTime") or "")[11:16]
    return f"{indent}[{stamp}] {who}: " + text.replace("\n", "\n" + indent + "    ")


def collect(api, stats: SyncStats, group_table: dict[str, set[str]], now: datetime | None = None) -> Iterator[ExternalDoc]:
    now = now or datetime.now(timezone.utc)
    oldest = (now - timedelta(days=settings.msteams_lookback_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    cutoff = oldest.strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted = settings.msteams_teams

    for team in api.teams():
        tid, team_name = team["id"], team.get("displayName") or team["id"]
        if wanted and team_name.lower() not in wanted and tid.lower() not in wanted:
            continue
        team_group: str | None = None  # resolved the first time a standard channel needs it
        team_failed = False
        try:
            channels = list(api.channels(tid))
        except httpx.HTTPError:
            stats.note(f"Team {team_name}: could not list its channels; team skipped")
            continue

        for ch in channels:
            cid, ch_name = ch["id"], ch.get("displayName") or ch["id"]
            kind = (ch.get("membershipType") or "standard").lower()
            label = f"{team_name} / {ch_name}"
            try:
                if kind == "standard":
                    if team_failed:
                        continue
                    if team_group is None:
                        try:
                            members = _emails(api.team_members(tid))
                        except httpx.HTTPError:
                            team_failed = True
                            stats.note(f"Team {team_name}: could not read its members; its standard channels were skipped")
                            continue
                        team_group = f"msteams:team:{tid}".lower()
                        group_table[team_group] = members
                    group = team_group
                elif kind in ("private", "shared"):
                    group = f"msteams:channel:{cid}".lower()
                    group_table[group] = _emails(api.channel_members(tid, cid, everyone=(kind == "shared")))
                else:
                    stats.skip(f"{label}: unknown channel type {kind!r}")
                    continue
            except httpx.HTTPError:
                stats.skip(f"{label}: could not read who has access")
                continue

            by_day: dict[str, list[tuple[str, list[str]]]] = {}
            try:
                count = 0
                for msg in api.messages(tid, cid, oldest):
                    count += 1
                    if count > MAX_MESSAGES_PER_CHANNEL:
                        stats.note(f"{label}: very busy channel; only the most recent {MAX_MESSAGES_PER_CHANNEL} threads were read")
                        break
                    created = msg.get("createdDateTime") or ""
                    if (msg.get("lastModifiedDateTime") or created) < cutoff:
                        continue  # no activity in the window
                    lines = [l for l in [_line(msg)] if l]
                    for reply in sorted(api.replies(tid, cid, msg["id"]), key=lambda r: r.get("createdDateTime") or ""):
                        reply_line = _line(reply, indent="    ")
                        if reply_line:
                            lines.append(reply_line)
                    if lines and created >= cutoff:
                        by_day.setdefault(created[:10], []).append((created, lines))
            except httpx.HTTPError:
                stats.skip(f"{label}: could not read its messages")
                continue

            for day, threads in sorted(by_day.items()):
                body = "\n".join(line for _, lines in sorted(threads, key=lambda t: t[0]) for line in lines)
                yield ExternalDoc(
                    external_id=f"msteams:{cid}:{day}",
                    title=f"Teams {label} on {day}",
                    url=ch.get("webUrl", ""),
                    acl=[("group", group)],
                    version=hashlib.sha256(body.encode()).hexdigest(),
                    load_body=lambda body=body: body,
                    classification=settings.msteams_classification,
                )


def configured() -> bool:
    return bool(settings.msteams_tenant_id and settings.msteams_client_id and settings.msteams_client_secret)


def make_api() -> TeamsAPI:
    return TeamsAPI(settings.msteams_tenant_id, settings.msteams_client_id, settings.msteams_client_secret)
