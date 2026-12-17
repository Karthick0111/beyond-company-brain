"""Slack connector.

Auth: a bot token (CB_SLACK_BOT_TOKEN, "xoxb-...") with read-only scopes:
  channels:read  channels:history  groups:read  groups:history  users:read  users:read.email

It only indexes channels the bot has been invited to, so adding a channel to
Company Brain is an explicit act by someone in that channel. CB_SLACK_CHANNELS
can narrow that further. Direct messages and group DMs are never indexed.

Each channel becomes one document per day, covering the last
CB_SLACK_LOOKBACK_DAYS days.

How Slack access maps to Company Brain access:
  public channel  -> everyone
  private channel -> exactly the current members (by email), re-read every sync
"""
from __future__ import annotations

import hashlib
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Iterator

import httpx

from ..config import settings
from .base import ExternalDoc, SyncStats

NAME = "slack"
_SKIP_SUBTYPES = {"channel_join", "channel_leave", "channel_topic", "channel_purpose", "channel_name", "bot_add", "bot_remove"}


class SlackError(Exception):
    pass


class SlackAPI:
    """Thin wrapper over the Slack Web API."""

    def __init__(self, token: str):
        self._http = httpx.Client(timeout=30, headers={"Authorization": f"Bearer {token}"})

    def _call(self, method: str, **params) -> dict:
        for attempt in range(6):
            r = self._http.get(f"https://slack.com/api/{method}", params=params)
            if r.status_code == 429 and attempt < 5:
                time.sleep(int(r.headers.get("Retry-After", "5")))
                continue
            r.raise_for_status()
            data = r.json()
            if not data.get("ok"):
                raise SlackError(f"{method}: {data.get('error', 'unknown error')}")
            return data
        raise SlackError(f"{method}: rate limited")

    def _paged(self, method: str, key: str, **params) -> Iterator[dict]:
        cursor = ""
        while True:
            data = self._call(method, limit=200, **params, **({"cursor": cursor} if cursor else {}))
            yield from data.get(key, [])
            cursor = data.get("response_metadata", {}).get("next_cursor", "")
            if not cursor:
                return

    def workspace_url(self) -> str:
        return self._call("auth.test").get("url", "")

    def channels(self) -> Iterator[dict]:
        """Channels the bot is a member of."""
        return self._paged("users.conversations", "channels", types="public_channel,private_channel", exclude_archived="true")

    def members(self, channel_id: str) -> list[str]:
        return list(self._paged("conversations.members", "members", channel=channel_id))

    def users(self) -> Iterator[dict]:
        return self._paged("users.list", "members")

    def history(self, channel_id: str, oldest: float) -> Iterator[dict]:
        return self._paged("conversations.history", "messages", channel=channel_id, oldest=f"{oldest:.6f}")

    def replies(self, channel_id: str, thread_ts: str) -> list[dict]:
        return list(self._paged("conversations.replies", "messages", channel=channel_id, ts=thread_ts))[1:]


def _clean(text: str, names: dict[str, str]) -> str:
    text = re.sub(r"<@([A-Z0-9]+)>", lambda m: "@" + names.get(m.group(1), "someone"), text)
    text = re.sub(r"<#[A-Z0-9]+\|([^>]*)>", r"#\1", text)
    text = re.sub(r"<(https?://[^|>]+)\|([^>]+)>", r"\2 (\1)", text)
    text = re.sub(r"<(https?://[^>]+)>", r"\1", text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _line(msg: dict, names: dict[str, str], indent: str = "") -> str | None:
    if msg.get("subtype") in _SKIP_SUBTYPES or not msg.get("text"):
        return None
    when = datetime.fromtimestamp(float(msg["ts"]), tz=timezone.utc).strftime("%H:%M")
    who = names.get(msg.get("user", ""), msg.get("username") or "unknown")
    return f"{indent}[{when}] {who}: {_clean(msg['text'], names)}"


def collect(api, stats: SyncStats, now: datetime | None = None) -> Iterator[ExternalDoc]:
    now = now or datetime.now(timezone.utc)
    oldest = (now - timedelta(days=settings.slack_lookback_days)).replace(hour=0, minute=0, second=0, microsecond=0)
    base_url = api.workspace_url()

    names: dict[str, str] = {}
    emails: dict[str, str] = {}
    for u in api.users():
        profile = u.get("profile", {})
        names[u["id"]] = profile.get("real_name") or u.get("real_name") or u.get("name", "unknown")
        if profile.get("email") and not u.get("deleted") and not u.get("is_bot"):
            emails[u["id"]] = profile["email"].lower()

    for ch in api.channels():
        name, cid = ch.get("name", ch["id"]), ch["id"]
        if ch.get("is_im") or ch.get("is_mpim"):
            continue
        if settings.slack_channels and name.lower() not in settings.slack_channels and cid.lower() not in settings.slack_channels:
            continue
        if ch.get("is_private"):
            acl = [("email", emails[m]) for m in api.members(cid) if m in emails]
            if not acl:
                stats.skip(f"#{name}: could not resolve any member emails")
                continue
        else:
            acl = [("everyone", "")]

        by_day: dict[str, list[str]] = {}
        for msg in sorted(api.history(cid, oldest.timestamp()), key=lambda m: float(m["ts"])):
            line = _line(msg, names)
            if line is None:
                continue
            day = datetime.fromtimestamp(float(msg["ts"]), tz=timezone.utc).strftime("%Y-%m-%d")
            lines = by_day.setdefault(day, [])
            lines.append(line)
            if msg.get("reply_count"):
                for reply in api.replies(cid, msg["ts"]):
                    reply_line = _line(reply, names, indent="    ")
                    if reply_line:
                        lines.append(reply_line)

        for day, lines in sorted(by_day.items()):
            body = "\n".join(lines)
            yield ExternalDoc(
                external_id=f"slack:{cid}:{day}",
                title=f"Slack #{name} on {day}",
                url=f"{base_url}archives/{cid}" if base_url else "",
                acl=acl,
                version=hashlib.sha256(body.encode()).hexdigest(),
                load_body=lambda body=body: body,
                classification=settings.slack_classification,
            )


def configured() -> bool:
    return bool(settings.slack_bot_token)


def make_api() -> SlackAPI:
    return SlackAPI(settings.slack_bot_token)
