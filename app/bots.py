"""Slack and Microsoft Teams bots: ask Company Brain from a private chat.

Rules both bots follow
  * Answers go only to a one-to-one chat with the person who asked. An answer is built
    from what THAT person may read, so posting it in a channel or group chat would show
    it to people who may not. In a channel the bot replies only "message me directly".
  * The person is identified by the platform (never by anything typed in the message),
    matched by email to an active Company Brain account, and then answered through the
    same code path as the web app: same access rules, redaction, audit log, rate limit.
    Guests, bots, people from another workspace/tenant and unknown emails get no answers.
  * Every incoming request is authenticated before anything else happens: Slack by its
    request signature, Teams by the Bot Framework's signed token.
  * The platform is acknowledged at once and the answer is sent afterwards, because both
    platforms retry (and would duplicate) slow responses. Deliveries are de-duplicated.

Slack: an app with bot scopes chat:write, im:history, users:read, users:read.email
(app_mentions:read optional), subscribed to message.im, with its Request URL set to
<public url>/api/slack/events. Set CB_SLACK_BOT_TOKEN, CB_SLACK_SIGNING_SECRET and
CB_SLACK_TEAM_ID.

Teams: an Azure Bot (single tenant) with the Teams channel, messaging endpoint
<public url>/api/teams/messages, and Microsoft Graph application permission
User.Read.All on its app registration. Set CB_TEAMS_BOT_APP_ID, CB_TEAMS_BOT_APP_SECRET
and CB_TEAMS_BOT_TENANT_ID.
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import re
import sqlite3
import threading
import time

import httpx
import jwt

from . import audit, chat, db
from .access import load_principal
from .config import settings

log = logging.getLogger("company_brain.bots")
DM_ONLY = "I only answer in a direct message, so that answers stay private to the person who asked. Message me directly."
UNKNOWN = "I couldn't match your account to a Company Brain account, so I can't answer. Ask your administrator to add you."
HELP = "Ask me a question about the company. Send `new` to start a fresh conversation."
run_inline = False  # tests set this so the answer is produced before the HTTP response returns


def _background(fn, *args) -> None:
    def work():
        conn = db.connect()
        try:
            fn(conn, *args)
        except Exception:
            log.exception("Bot message handling failed")
        finally:
            conn.close()

    if run_inline:
        work()
    else:
        threading.Thread(target=work, daemon=True, name="bot-message").start()


def first_delivery(conn: sqlite3.Connection, event_id: str) -> bool:
    """True the first time an event id is seen. Platforms redeliver; the work must happen once."""
    try:
        conn.execute("INSERT INTO bot_events (id) VALUES (?)", (event_id[:200],))
        conn.execute("DELETE FROM bot_events WHERE received_at < datetime('now', '-1 day')")
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False


_DOC = re.compile(r"\s*\[doc:\d+\]")


def answer(conn: sqlite3.Connection, platform: str, chat_id: str, email: str | None, text: str) -> str:
    """The reply for one private message from the person with this (platform-verified) email."""
    row = conn.execute("SELECT id FROM users WHERE email = ? AND active = 1", ((email or "").strip().lower(),)).fetchone() if email else None
    p = load_principal(conn, row["id"]) if row else None
    if p is None:
        audit.log(conn, None, "bot_unknown_user", platform=platform, email=(email or "")[:120])
        return UNKNOWN
    text = text.strip()
    if text.lower() in ("new", "reset", "start over"):
        conn.execute("DELETE FROM bot_chats WHERE platform = ? AND chat_id = ?", (platform, chat_id))
        conn.commit()
        return "Started a new conversation."
    if not text or text.lower() in ("help", "hi", "hello"):
        return HELP
    link = conn.execute(
        "SELECT b.conversation_id FROM bot_chats b JOIN conversations c ON c.id = b.conversation_id "
        "WHERE b.platform = ? AND b.chat_id = ? AND c.user_id = ?", (platform, chat_id, p.id)).fetchone()
    try:
        result = chat.handle(conn, p, text, link["conversation_id"] if link else None, channel=platform)
    except chat.ChatError as exc:
        return exc.message
    conn.execute("INSERT OR REPLACE INTO bot_chats (platform, chat_id, conversation_id) VALUES (?, ?, ?)",
                 (platform, chat_id, result["conversation_id"]))
    conn.commit()
    out = _DOC.sub("", result["answer"])
    docs = [s for s in result["sources"] if not s.get("partner")]
    if docs:
        out += "\n\nSources: " + "; ".join(
            f"{s['title']} ({s['classification_label']})" + (f" {s['url']}" if str(s.get("url", "")).startswith("https://") else "") for s in docs)
    if result.get("actions"):
        out += "\n\nThis needs your approval before anything is created. Open Company Brain in your browser to review it."
    if result.get("note"):
        out += f"\n\n_{result['note']}_"
    return out + "\n\n_AI answer; check sources before acting on it._"


# ---------------------------------------------------------------- Slack

def slack_enabled() -> bool:
    return bool(settings.slack_bot_token and settings.slack_signing_secret and settings.slack_team_id)


def slack_verify(raw: bytes, timestamp: str, signature: str, now: float | None = None) -> bool:
    try:
        if abs((now or time.time()) - int(timestamp)) > 300:
            return False
    except (TypeError, ValueError):
        return False
    expected = "v0=" + hmac.new(settings.slack_signing_secret.encode(), b"v0:" + timestamp.encode() + b":" + raw, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


class SlackClient:
    def __init__(self, token: str):
        self._http = httpx.Client(base_url="https://slack.com/api/", timeout=30, headers={"Authorization": f"Bearer {token}"})

    def user(self, user_id: str) -> dict:
        data = self._http.get("users.info", params={"user": user_id}).json()
        return data.get("user") or {} if data.get("ok") else {}

    def post(self, channel: str, text: str, thread_ts: str | None = None) -> None:
        body = {"channel": channel, "text": text[:39000], "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        data = self._http.post("chat.postMessage", json=body).json()
        if not data.get("ok"):
            log.warning("Slack refused a reply: %s", data.get("error"))


slack_client = None  # tests replace this


def _slack() -> SlackClient:
    global slack_client
    if slack_client is None:
        slack_client = SlackClient(settings.slack_bot_token)
    return slack_client


def to_slack(text: str) -> str:
    """Company Brain writes Markdown; Slack has its own lighter markup."""
    text = re.sub(r"\*\*(.+?)\*\*", r"*\1*", text)
    text = re.sub(r"^#{1,6}\s*(.+)$", r"*\1*", text, flags=re.M)
    return re.sub(r"\[([^\]]+)\]\((https?://[^)\s]+)\)", r"<\2|\1>", text)


def slack_event(payload: dict) -> None:
    """Called after the signature has been verified and Slack has been acknowledged."""
    event = payload.get("event") or {}
    if payload.get("type") != "event_callback" or payload.get("team_id") != settings.slack_team_id:
        return
    if event.get("bot_id") or event.get("subtype") or not event.get("user") or not event.get("channel"):
        return  # our own replies, edits, joins and other non-questions
    if event.get("type") == "app_mention" or (event.get("type") == "message" and event.get("channel_type") != "im"):
        if event.get("type") == "app_mention":
            _background(lambda conn: first_delivery(conn, "slack:" + str(payload.get("event_id"))) and
                        _slack().post(event["channel"], DM_ONLY, event.get("thread_ts") or event.get("ts")))
        return
    if event.get("type") != "message":
        return

    def work(conn):
        if not first_delivery(conn, "slack:" + str(payload.get("event_id"))):
            return
        user = _slack().user(event["user"])
        outsider = (not user or user.get("deleted") or user.get("is_bot") or user.get("is_restricted") or user.get("is_ultra_restricted")
                    or user.get("is_stranger") or user.get("team_id") != settings.slack_team_id)
        email = None if outsider else (user.get("profile") or {}).get("email")
        _slack().post(event["channel"], to_slack(answer(conn, "slack", event["channel"], email, event.get("text") or "")))

    _background(work)


# ---------------------------------------------------------------- Microsoft Teams

BF_OPENID = "https://login.botframework.com/v1/.well-known/openidconfiguration"
BF_ISSUER = "https://api.botframework.com"
_bf_keys: dict = {"at": 0.0, "keys": {}}
_key_lock = threading.Lock()


def teams_enabled() -> bool:
    return bool(settings.teams_bot_app_id and settings.teams_bot_app_secret and settings.teams_bot_tenant_id)


def bot_framework_keys() -> dict[str, dict]:
    """The Bot Framework's current signing keys by key id, refreshed at least daily."""
    with _key_lock:
        if time.time() - _bf_keys["at"] > 12 * 3600 or not _bf_keys["keys"]:
            with httpx.Client(timeout=15) as http:
                jwks_uri = http.get(BF_OPENID).raise_for_status().json()["jwks_uri"]
                keys = http.get(jwks_uri).raise_for_status().json()["keys"]
            _bf_keys.update(at=time.time(), keys={k["kid"]: k for k in keys if k.get("kid")})
        return _bf_keys["keys"]


def teams_verify(authorization: str, activity: dict) -> bool:
    """Is this request really from the Bot Framework, for this bot, about this conversation's service?"""
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        return False
    try:
        jwk = bot_framework_keys().get(jwt.get_unverified_header(token).get("kid"))
        if jwk is None or "msteams" not in (jwk.get("endorsements") or []) or activity.get("channelId") != "msteams":
            return False
        claims = jwt.decode(token, jwt.PyJWK(jwk).key, algorithms=["RS256"], audience=settings.teams_bot_app_id, issuer=BF_ISSUER, leeway=300,
                            options={"require": ["exp", "iss", "aud"]})
    except (jwt.PyJWTError, httpx.HTTPError, KeyError, ValueError):
        return False
    service_url = claims.get("serviceurl") or claims.get("serviceUrl")
    # Replies (which carry our own token) go to serviceUrl, so it must be the one Microsoft signed.
    return bool(service_url) and service_url == activity.get("serviceUrl") and str(service_url).startswith("https://")


class TeamsClient:
    def __init__(self, app_id: str, secret: str, tenant: str):
        self._app_id, self._secret, self._tenant = app_id, secret, tenant
        self._http = httpx.Client(timeout=30)
        self._tokens: dict[str, tuple[str, float]] = {}

    def _token(self, scope: str) -> dict:
        token, expires = self._tokens.get(scope, ("", 0.0))
        if time.time() > expires - 120:
            r = self._http.post(f"https://login.microsoftonline.com/{self._tenant}/oauth2/v2.0/token",
                                data={"grant_type": "client_credentials", "client_id": self._app_id, "client_secret": self._secret, "scope": scope})
            r.raise_for_status()
            data = r.json()
            token, expires = data["access_token"], time.time() + int(data.get("expires_in", 3600))
            self._tokens[scope] = (token, expires)
        return {"Authorization": f"Bearer {token}"}

    def user_email(self, aad_object_id: str) -> str | None:
        """Email of a member (not a guest) of our own tenant, from Microsoft Entra."""
        r = self._http.get(f"https://graph.microsoft.com/v1.0/users/{aad_object_id}",
                           params={"$select": "mail,userPrincipalName,userType,accountEnabled"}, headers=self._token("https://graph.microsoft.com/.default"))
        if r.status_code != 200:
            return None
        u = r.json()
        if (u.get("userType") or "Member") != "Member" or u.get("accountEnabled") is False:
            return None
        return u.get("mail") or u.get("userPrincipalName")

    def reply(self, activity: dict, text: str) -> None:
        url = f"{activity['serviceUrl'].rstrip('/')}/v3/conversations/{activity['conversation']['id']}/activities/{activity['id']}"
        body = {"type": "message", "from": activity["recipient"], "recipient": activity["from"], "conversation": activity["conversation"],
                "replyToId": activity["id"], "text": text[:25000], "textFormat": "markdown"}
        r = self._http.post(url, json=body, headers=self._token("https://api.botframework.com/.default"))
        if r.status_code >= 300:
            log.warning("Teams refused a reply: %s", r.status_code)


teams_client = None  # tests replace this


def _teams() -> TeamsClient:
    global teams_client
    if teams_client is None:
        teams_client = TeamsClient(settings.teams_bot_app_id, settings.teams_bot_app_secret, settings.teams_bot_tenant_id)
    return teams_client


_MENTION = re.compile(r"<at>.*?</at>", re.S)


def teams_activity(activity: dict) -> None:
    """Called after the Bot Framework token has been verified."""
    conversation, sender = activity.get("conversation") or {}, activity.get("from") or {}
    if activity.get("type") != "message" or not activity.get("id") or not conversation.get("id"):
        return
    tenant = conversation.get("tenantId") or ((activity.get("channelData") or {}).get("tenant") or {}).get("id")
    if tenant != settings.teams_bot_tenant_id:
        return  # another organization's Teams: say nothing at all

    def work(conn):
        if not first_delivery(conn, f"teams:{conversation['id']}:{activity['id']}"):
            return
        if conversation.get("conversationType") != "personal" or conversation.get("isGroup"):
            _teams().reply(activity, DM_ONLY)
            return
        email = _teams().user_email(sender["aadObjectId"]) if sender.get("aadObjectId") else None
        text = _MENTION.sub("", activity.get("text") or "")
        _teams().reply(activity, answer(conn, "teams", conversation["id"], email, text))

    _background(work)
