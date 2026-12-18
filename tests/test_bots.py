"""Slack and Teams bots: authenticated requests only, private chats only, each person's own access."""
import dataclasses
import hashlib
import hmac
import json
import time
import urllib.parse

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from app import bots, config

SECRET = "test-signing-secret"


class FakeSlack:
    def __init__(self):
        self.posts, self.blocks, self.updates = [], [], []
        self.people = {
            "U-ERIN": {"team_id": "T-ACME", "profile": {"email": "Erin@acme.test"}},
            "U-DAVE": {"team_id": "T-ACME", "profile": {"email": "dave@acme.test"}},
            "U-GUEST": {"team_id": "T-ACME", "is_restricted": True, "profile": {"email": "dave@acme.test"}},
            "U-OTHER": {"team_id": "T-OTHER", "profile": {"email": "dave@acme.test"}},
            "U-NOBODY": {"team_id": "T-ACME", "profile": {"email": "stranger@acme.test"}},
        }

    def user(self, uid):
        return self.people.get(uid, {})

    def post(self, channel, text, thread_ts=None):
        self.posts.append((channel, text, thread_ts))

    def post_blocks(self, channel, text, blocks):
        self.posts.append((channel, text, None))
        self.blocks.append((channel, blocks))

    def update(self, channel, ts, text, blocks):
        self.updates.append((channel, ts, blocks))


class FakeTeams:
    def __init__(self):
        self.replies, self.cards = [], []
        self.directory = {"aad-erin": "erin@acme.test", "aad-dave": "Dave@acme.test", "aad-guest": None}

    def user_email(self, oid):
        return self.directory.get(oid)

    def reply(self, activity, text, card=None):
        self.replies.append((activity["conversation"]["id"], text))
        if card:
            self.cards.append((activity["conversation"]["id"], card))


@pytest.fixture()
def slack(client, conn, monkeypatch):
    monkeypatch.setattr(bots, "settings", dataclasses.replace(config.settings, slack_bot_token="xoxb-test-not-real"))
    fake = FakeSlack()
    monkeypatch.setattr(bots, "slack_client", fake)
    monkeypatch.setattr(bots, "run_inline", True)
    counter = iter(range(10_000))

    def send(event: dict, team="T-ACME", event_id=None, sign=True, age=0, raw=None):
        body = raw or json.dumps({"type": "event_callback", "team_id": team, "event_id": event_id or f"Ev{next(counter)}-{time.time_ns()}", "event": event}).encode()
        ts = str(int(time.time()) - age)
        sig = "v0=" + hmac.new(SECRET.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
        return client.post("/api/slack/events", content=body, headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig if sign else "v0=bad"})

    def press(user, channel, value, blocks=(), team="T-ACME", sign=True, action_id="cb_outcome_1"):
        payload = {"type": "block_actions", "team": {"id": team}, "user": {"id": user}, "channel": {"id": channel},
                   "message": {"ts": "9.9", "text": "the answer", "blocks": list(blocks)}, "actions": [{"action_id": action_id, "value": value}]}
        body = urllib.parse.urlencode({"payload": json.dumps(payload)}).encode()
        ts = str(int(time.time()))
        sig = "v0=" + hmac.new(SECRET.encode(), b"v0:" + ts.encode() + b":" + body, hashlib.sha256).hexdigest()
        return client.post("/api/slack/interactions", content=body, headers={"X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig if sign else "v0=bad",
                                                                              "Content-Type": "application/x-www-form-urlencoded"})

    fake.press = press
    fake.send = send
    fake.dm = lambda user, text, channel=None, **kw: send({"type": "message", "channel_type": "im", "user": user, "channel": channel or f"D-{user}", "text": text, "ts": "1.0"}, **kw)
    yield fake
    conn.execute("DELETE FROM bot_chats")
    conn.execute("DELETE FROM bot_events")
    conn.commit()


def test_slack_answers_each_person_with_their_own_access(slack, conn):
    assert slack.dm("U-DAVE", "salary bands").status_code == 200
    assert slack.dm("U-ERIN", "salary bands").status_code == 200
    dave, erin = slack.posts[0], slack.posts[1]
    assert dave[0] == "D-U-DAVE" and "Salary Bands" in dave[1] and "Sources:" in dave[1] and "[doc:" not in dave[1]
    assert "Salary Bands" not in erin[1] and "L5" not in erin[1]
    slack.dm("U-ERIN", "paid time off policy")
    assert "*Paid Time Off Policy*" in slack.posts[-1][1] and "**" not in slack.posts[-1][1]      # Slack markup, not Markdown
    row = conn.execute("SELECT detail FROM audit_log WHERE action = 'chat' ORDER BY id DESC LIMIT 1").fetchone()
    assert json.loads(row["detail"])["channel"] == "slack"


def test_slack_refuses_guests_outsiders_and_unknown_people(slack):
    for user in ("U-GUEST", "U-OTHER", "U-NOBODY", "U-MISSING"):
        slack.dm(user, "salary bands")
        assert slack.posts[-1][1] == bots.UNKNOWN, user
    before = len(slack.posts)
    slack.dm("U-DAVE", "salary bands", team="T-OTHER")                       # event from another workspace
    assert len(slack.posts) == before


def test_slack_rejects_unsigned_stale_and_replayed_requests(slack):
    assert slack.dm("U-DAVE", "salary bands", sign=False).status_code == 401
    assert slack.dm("U-DAVE", "salary bands", age=3600).status_code == 401
    assert slack.posts == []
    assert slack.dm("U-DAVE", "salary bands", event_id="Ev-same").status_code == 200
    assert slack.dm("U-DAVE", "salary bands", event_id="Ev-same").status_code == 200   # Slack's retry
    assert len(slack.posts) == 1
    r = slack.send({}, raw=json.dumps({"type": "url_verification", "challenge": "abc123"}).encode())
    assert r.json() == {"challenge": "abc123"}


def test_slack_never_answers_in_channels_and_ignores_bots(slack):
    slack.send({"type": "message", "channel_type": "channel", "user": "U-DAVE", "channel": "C-GENERAL", "text": "salary bands", "ts": "5.0"})
    slack.send({"type": "message", "channel_type": "im", "user": "U-DAVE", "channel": "D1", "text": "salary bands", "bot_id": "B1"})
    slack.send({"type": "message", "channel_type": "im", "user": "U-DAVE", "channel": "D1", "text": "edited", "subtype": "message_changed"})
    assert slack.posts == []
    slack.send({"type": "app_mention", "user": "U-DAVE", "channel": "C-GENERAL", "text": "<@BOT> salary bands", "ts": "7.0"})
    assert slack.posts == [("C-GENERAL", bots.DM_ONLY, "7.0")]


def test_conversations_continue_and_reset(slack, conn):
    slack.dm("U-ERIN", "paid time off policy")
    slack.dm("U-ERIN", "expense policy")
    one = conn.execute("SELECT conversation_id FROM bot_chats WHERE chat_id = 'D-U-ERIN'").fetchone()["conversation_id"]
    assert conn.execute("SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?", (one,)).fetchone()["n"] == 4
    slack.dm("U-ERIN", "new")
    assert slack.posts[-1][1] == "Started a new conversation."
    slack.dm("U-ERIN", "expense policy")
    assert conn.execute("SELECT conversation_id FROM bot_chats WHERE chat_id = 'D-U-ERIN'").fetchone()["conversation_id"] != one
    # Someone else in the same chat id can never continue Erin's conversation.
    slack.dm("U-DAVE", "expense policy", channel="D-U-ERIN")
    mine = conn.execute("SELECT c.user_id, u.email FROM bot_chats b JOIN conversations c ON c.id = b.conversation_id JOIN users u ON u.id = c.user_id WHERE b.chat_id = 'D-U-ERIN'").fetchone()
    assert mine["email"] == "dave@acme.test"


# ---------------------------------------------------------------- Teams

@pytest.fixture()
def teams(client, conn, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="k1", endorsements=["msteams"])
    other = dict(jwk, kid="k2", endorsements=["webchat"])
    monkeypatch.setattr(bots, "bot_framework_keys", lambda: {"k1": jwk, "k2": other})
    fake = FakeTeams()
    monkeypatch.setattr(bots, "teams_client", fake)
    monkeypatch.setattr(bots, "run_inline", True)
    counter = iter(range(10_000))

    def send(text="salary bands", who="aad-dave", kind="personal", tenant="tenant-acme", service="https://smba.trafficmanager.net/emea/", activity_id=None,
             token_claims=None, kid="k1", signer=key, auth=True, conv=None, value=None):
        activity = {**({"value": value} if value is not None else {}), "type": "message", "id": activity_id or f"a{next(counter)}-{time.time_ns()}", "channelId": "msteams", "serviceUrl": service, "text": text,
                    "from": {"id": "29:x", "aadObjectId": who}, "recipient": {"id": "28:bot"},
                    "conversation": {"id": conv or f"conv-{who}-{kind}", "conversationType": kind, "tenantId": tenant, "isGroup": kind != "personal"}}
        claims = {"iss": "https://api.botframework.com", "aud": "bot-app-id", "serviceurl": "https://smba.trafficmanager.net/emea/",
                  "exp": int(time.time()) + 600, "nbf": int(time.time()) - 10, **(token_claims or {})}
        token = jwt.encode(claims, signer, algorithm="RS256", headers={"kid": kid})
        return client.post("/api/teams/messages", json=activity, headers={"Authorization": f"Bearer {token}"} if auth else {})

    fake.send = send
    yield fake
    conn.execute("DELETE FROM bot_chats")
    conn.execute("DELETE FROM bot_events")
    conn.commit()


def test_teams_answers_each_person_with_their_own_access(teams):
    assert teams.send(who="aad-dave").status_code == 202
    assert teams.send(who="aad-erin").status_code == 202
    assert "Salary Bands" in teams.replies[0][1] and "Salary Bands" not in teams.replies[1][1]
    teams.send(who="aad-guest")
    teams.send(who="aad-unknown")
    assert teams.replies[2][1] == bots.UNKNOWN and teams.replies[3][1] == bots.UNKNOWN
    teams.send(who="aad-dave", kind="channel", text="<at>Company Brain</at> salary bands")
    teams.send(who="aad-dave", kind="groupChat")
    assert teams.replies[4][1] == bots.DM_ONLY and teams.replies[5][1] == bots.DM_ONLY
    before = len(teams.replies)
    teams.send(who="aad-dave", tenant="tenant-other")                           # another organization: silence
    teams.send(who="aad-dave", activity_id="same")
    teams.send(who="aad-dave", activity_id="same")                              # redelivery
    assert len(teams.replies) == before + 1


def test_teams_rejects_requests_that_are_not_from_the_bot_framework(teams):
    stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad = [
        dict(auth=False),
        dict(signer=stranger),                                                  # signed by someone else
        dict(token_claims={"aud": "another-bot"}),
        dict(token_claims={"iss": "https://evil.example"}),
        dict(token_claims={"exp": int(time.time()) - 3600}),
        dict(service="https://attacker.example/"),                              # would send our reply (and token) elsewhere
        dict(kid="k2"),                                                         # key not endorsed for Teams
        dict(kid="missing"),
    ]
    for case in bad:
        assert teams.send(**case).status_code == 401, case
    assert teams.replies == []
