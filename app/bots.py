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
  * The bot writes first in one case only: a partner company's answer that arrived after
    the person stopped waiting. It goes to the private chat the question was asked in, only
    while that chat is still on the same conversation and the person's account is active.
    It is stored before it is sent and retried for up to a day.
  * The platform is acknowledged at once and the answer is sent afterwards, because both
    platforms retry (and would duplicate) slow responses. Deliveries are de-duplicated.

Slack: an app with bot scopes chat:write, im:history, users:read, users:read.email
(app_mentions:read optional), subscribed to message.im, with its Request URL set to
<public url>/api/slack/events, and Interactivity on with its Request URL set to
<public url>/api/slack/interactions (for buttons). Set CB_SLACK_BOT_TOKEN, CB_SLACK_SIGNING_SECRET and
CB_SLACK_TEAM_ID.

Teams: an Azure Bot (single tenant) with the Teams channel, messaging endpoint
<public url>/api/teams/messages, and Microsoft Graph application permission
User.Read.All on its app registration. Set CB_TEAMS_BOT_APP_ID, CB_TEAMS_BOT_APP_SECRET
and CB_TEAMS_BOT_TENANT_ID.
"""
from __future__ import annotations

import hashlib
import hmac
import json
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


ASK_OUTCOME = "Did this fix work?"
OUTCOME_SAID = {"worked": "You reported that this fix worked. That was passed on without your name.",
                "failed": "You reported that this fix did not work. That was passed on without your name."}


def _person(conn: sqlite3.Connection, email: str | None):
    row = conn.execute("SELECT id FROM users WHERE email = ? AND active = 1", ((email or "").strip().lower(),)).fetchone() if email else None
    return load_principal(conn, row["id"]) if row else None


def answer(conn: sqlite3.Connection, platform: str, chat_id: str, email: str | None, text: str) -> str:
    """The reply for one private message from the person with this (platform-verified) email."""
    return answer_and_fix(conn, platform, chat_id, email, text)[0]


def report(conn: sqlite3.Connection, platform: str, email: str | None, answer_id, worked) -> str:
    """Someone pressed "It worked" or "It did not". Only the person who was given that answer can report on it."""
    from . import community

    p = _person(conn, email)
    if p is None:
        audit.log(conn, None, "bot_unknown_user", platform=platform, email=(email or "")[:120])
        return UNKNOWN
    try:
        return OUTCOME_SAID[community.report_outcome(conn, p, int(answer_id), worked is True)["outcome"]]
    except (LookupError, TypeError, ValueError):
        return "That answer is not one you can report on."


def answer_and_fix(conn: sqlite3.Connection, platform: str, chat_id: str, email: str | None, text: str) -> tuple[str, int | None]:
    """(the reply, the id of a fix from another company the person should be asked about, if the reply contains one)"""
    return _answer(conn, platform, chat_id, email, text)


def _answer(conn: sqlite3.Connection, platform: str, chat_id: str, email: str | None, text: str) -> tuple[str, int | None]:
    p = _person(conn, email)
    if p is None:
        audit.log(conn, None, "bot_unknown_user", platform=platform, email=(email or "")[:120])
        return UNKNOWN, None
    text = text.strip()
    if text.lower() in ("new", "reset", "start over"):
        conn.execute("DELETE FROM bot_chats WHERE platform = ? AND chat_id = ?", (platform, chat_id))
        conn.commit()
        return "Started a new conversation.", None
    if not text or text.lower() in ("help", "hi", "hello"):
        return HELP, None
    link = conn.execute(
        "SELECT b.conversation_id FROM bot_chats b JOIN conversations c ON c.id = b.conversation_id "
        "WHERE b.platform = ? AND b.chat_id = ? AND c.user_id = ?", (platform, chat_id, p.id)).fetchone()
    try:
        result = chat.handle(conn, p, text, link["conversation_id"] if link else None, channel=platform)
    except chat.ChatError as exc:
        return exc.message, None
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
    fix = next((s["community_answer"] for s in result["sources"] if s.get("community_answer")), None)
    return out + "\n\n_AI answer; check sources before acting on it._", fix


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

    def post(self, channel: str, text: str, thread_ts: str | None = None) -> bool:
        body = {"channel": channel, "text": text[:39000], "unfurl_links": False, "unfurl_media": False}
        if thread_ts:
            body["thread_ts"] = thread_ts
        data = self._http.post("chat.postMessage", json=body).json()
        if not data.get("ok"):
            log.warning("Slack refused a reply: %s", data.get("error"))
        return bool(data.get("ok"))


    def post_blocks(self, channel: str, text: str, blocks: list) -> bool:
        data = self._http.post("chat.postMessage", json={"channel": channel, "text": text[:39000], "blocks": blocks, "unfurl_links": False,
                                                         "unfurl_media": False}).json()
        if not data.get("ok"):
            log.warning("Slack refused a reply: %s", data.get("error"))
        return bool(data.get("ok"))

    def update(self, channel: str, ts: str, text: str, blocks: list) -> bool:
        data = self._http.post("chat.update", json={"channel": channel, "ts": ts, "text": text[:39000], "blocks": blocks}).json()
        if not data.get("ok"):
            log.warning("Slack refused an update: %s", data.get("error"))
        return bool(data.get("ok"))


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


def _sections(text: str) -> list:
    """Slack shows blocks in place of the text, and a block holds 3000 characters."""
    parts, rest = [], text[:39000]
    while rest:
        cut = len(rest) if len(rest) <= 2900 else (rest.rfind("\n", 0, 2900) if rest.rfind("\n", 0, 2900) > 1000 else 2900)
        parts.append({"type": "section", "text": {"type": "mrkdwn", "text": rest[:cut]}})
        rest = rest[cut:].lstrip("\n")
    return parts


def slack_blocks(text: str, answer_id: int) -> list:
    button = lambda label, worked: {"type": "button", "action_id": f"cb_outcome_{worked}", "value": f"{answer_id}|{worked}",  # noqa: E731
                                    "text": {"type": "plain_text", "text": label}}
    return _sections(text) + [{"type": "section", "text": {"type": "mrkdwn", "text": f"*{ASK_OUTCOME}*"}},
                              {"type": "actions", "block_id": "cb_outcome", "elements": [button("It worked", 1), button("It did not", 0)]}]


def slack_interaction(payload: dict) -> None:
    """A button press, after the signature has been verified. Who pressed it comes from Slack, as for a message."""
    action = next((a for a in payload.get("actions") or [] if str(a.get("action_id", "")).startswith("cb_outcome_")), None)
    user, channel, message = payload.get("user") or {}, payload.get("channel") or {}, payload.get("message") or {}
    if payload.get("type") != "block_actions" or action is None or (payload.get("team") or {}).get("id") != settings.slack_team_id:
        return
    if not user.get("id") or not str(channel.get("id", "")).startswith("D") or not message.get("ts"):
        return  # only from a direct message with the bot
    answer_id, _, worked = str(action.get("value", "")).partition("|")

    def work(conn):
        who = _slack().user(user["id"])
        outsider = (not who or who.get("deleted") or who.get("is_bot") or who.get("is_restricted") or who.get("is_ultra_restricted")
                    or who.get("is_stranger") or who.get("team_id") != settings.slack_team_id)
        said = report(conn, "slack", None if outsider else (who.get("profile") or {}).get("email"), answer_id, worked == "1")
        if said not in OUTCOME_SAID.values():
            _slack().post(channel["id"], said)
            return
        # Replace the buttons with what was reported, so the message shows the state it is in.
        kept = [b for b in message.get("blocks") or [] if b.get("type") == "section" and ASK_OUTCOME not in json.dumps(b)]
        _slack().update(channel["id"], message["ts"], str(message.get("text", "")), kept + [{"type": "context", "elements": [{"type": "mrkdwn", "text": said}]}])

    _background(work)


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
        reply, fix = answer_and_fix(conn, "slack", event["channel"], email, event.get("text") or "")
        if fix:
            _slack().post_blocks(event["channel"], to_slack(reply), slack_blocks(to_slack(reply), fix))
        else:
            _slack().post(event["channel"], to_slack(reply))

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

    def reply(self, activity: dict, text: str, card: dict | None = None) -> None:
        url = f"{activity['serviceUrl'].rstrip('/')}/v3/conversations/{activity['conversation']['id']}/activities/{activity['id']}"
        body = {"type": "message", "from": activity["recipient"], "recipient": activity["from"], "conversation": activity["conversation"],
                "replyToId": activity["id"], "text": text[:25000], "textFormat": "markdown"}
        if card:
            body["attachments"] = [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]
        r = self._http.post(url, json=body, headers=self._token("https://api.botframework.com/.default"))
        if r.status_code >= 300:
            log.warning("Teams refused a reply: %s", r.status_code)


    def send(self, reference: dict, conversation_id: str, text: str) -> bool:
        """Write to a personal chat the bot has been messaged in before (not a reply to a particular message)."""
        url = f"{reference['serviceUrl'].rstrip('/')}/v3/conversations/{conversation_id}/activities"
        body = {"type": "message", "from": reference["bot"], "conversation": {"id": conversation_id}, "text": text[:25000], "textFormat": "markdown"}
        r = self._http.post(url, json=body, headers=self._token("https://api.botframework.com/.default"))
        if r.status_code >= 300:
            log.warning("Teams refused a message: %s", r.status_code)
        return r.status_code < 300


teams_client = None  # tests replace this


def _teams() -> TeamsClient:
    global teams_client
    if teams_client is None:
        teams_client = TeamsClient(settings.teams_bot_app_id, settings.teams_bot_app_secret, settings.teams_bot_tenant_id)
    return teams_client


_MENTION = re.compile(r"<at>.*?</at>", re.S)


def teams_card(answer_id: int) -> dict:
    submit = lambda label, worked: {"type": "Action.Submit", "title": label, "data": {"cb": "outcome", "answer": answer_id, "worked": worked}}  # noqa: E731
    return {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
            "body": [{"type": "TextBlock", "text": ASK_OUTCOME, "weight": "Bolder", "wrap": True}],
            "actions": [submit("It worked", True), submit("It did not", False)]}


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
        pressed = activity.get("value")
        if isinstance(pressed, dict) and pressed.get("cb") == "outcome":  # a button on our card, not a question
            _teams().reply(activity, report(conn, "teams", email, pressed.get("answer"), pressed.get("worked")))
            return
        text = _MENTION.sub("", activity.get("text") or "")
        reply, fix = answer_and_fix(conn, "teams", conversation["id"], email, text)
        # Kept so a late partner answer can be written to this chat. The service URL is the one Microsoft's token vouched for.
        conn.execute("UPDATE bot_chats SET reference = ? WHERE platform = 'teams' AND chat_id = ?",
                     (json.dumps({"serviceUrl": activity["serviceUrl"], "bot": activity.get("recipient") or {}}), conversation["id"]))
        conn.commit()
        if fix:
            _teams().reply(activity, reply, teams_card(fix))
        else:
            _teams().reply(activity, reply)

    _background(work)


# ---------------------------------------------------------------- messages the bot sends later

RETRY_SECONDS = (5, 30, 120, 600)
KEEP_TRYING_HOURS = 24


def notify(conn: sqlite3.Connection, user_id: int | None, conversation_id: int, text: str) -> int:
    """Queue `text` for the private Slack/Teams chat this conversation is being held in, if there is one.

    Only a chat still linked to this conversation, whose conversation belongs to this (active) person.
    Someone who has since sent `new` gets it in the web conversation only. The caller commits."""
    chats = conn.execute(
        "SELECT b.platform, b.chat_id FROM bot_chats b JOIN conversations c ON c.id = b.conversation_id JOIN users u ON u.id = c.user_id "
        "WHERE b.conversation_id = ? AND c.user_id = ? AND u.active = 1", (conversation_id, user_id)).fetchall()
    for c in chats:
        conn.execute("INSERT INTO bot_outbox (platform, chat_id, user_id, conversation_id, text, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                     (c["platform"], c["chat_id"], user_id, conversation_id, text, time.time()))
    return len(chats)


def _send_later(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[bool, str, bool]:
    """(sent, why not, worth trying again)"""
    chat_ = conn.execute(
        "SELECT b.reference FROM bot_chats b JOIN conversations c ON c.id = b.conversation_id JOIN users u ON u.id = c.user_id "
        "WHERE b.platform = ? AND b.chat_id = ? AND b.conversation_id = ? AND c.user_id = ? AND u.active = 1",
        (row["platform"], row["chat_id"], row["conversation_id"], row["user_id"])).fetchone()
    if chat_ is None:
        return False, "the chat has moved on to another conversation, or the account is no longer active", False
    text = _DOC.sub("", row["text"])
    try:
        if row["platform"] == "slack":
            if not slack_enabled():
                return False, "the Slack bot is not set up", False
            ok = _slack().post(row["chat_id"], to_slack(text))
        else:
            reference = json.loads(chat_["reference"] or "{}")
            if not teams_enabled() or not str(reference.get("serviceUrl", "")).startswith("https://"):
                return False, "the Teams bot is not set up, or this chat cannot be written to", False
            ok = _teams().send(reference, row["chat_id"], text)
    except Exception as exc:  # network trouble, a bad response: all worth another try
        return False, type(exc).__name__, True
    return ok is not False, "" if ok is not False else "the platform refused the message", True


def flush_outbox(conn: sqlite3.Connection) -> int:
    """Send queued bot messages that are due. Returns how many are still waiting."""
    now = time.time()
    for row in conn.execute("SELECT * FROM bot_outbox WHERE state = 'queued' AND next_attempt_at <= ? ORDER BY id LIMIT 50", (now,)).fetchall():
        sent, why, again = _send_later(conn, row)
        if sent:
            conn.execute("UPDATE bot_outbox SET state = 'sent', attempts = attempts + 1, text = '', last_error = '' WHERE id = ?", (row["id"],))
            audit.log(conn, row["user_id"], "bot_late_answer_sent", platform=row["platform"], conversation_id=row["conversation_id"])
        elif not again or now - row["created_at"] > KEEP_TRYING_HOURS * 3600:
            conn.execute("UPDATE bot_outbox SET state = 'failed', attempts = attempts + 1, text = '', last_error = ? WHERE id = ?", (why, row["id"]))
            audit.log(conn, row["user_id"], "bot_late_answer_abandoned", platform=row["platform"], conversation_id=row["conversation_id"], reason=why)
        else:
            wait = RETRY_SECONDS[min(row["attempts"], len(RETRY_SECONDS) - 1)]
            conn.execute("UPDATE bot_outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ? WHERE id = ?", (now + wait, why, row["id"]))
        conn.commit()
    conn.execute("DELETE FROM bot_outbox WHERE created_at < ?", (now - 7 * 86400,))
    conn.commit()
    return conn.execute("SELECT COUNT(*) AS n FROM bot_outbox WHERE state = 'queued'").fetchone()["n"]
