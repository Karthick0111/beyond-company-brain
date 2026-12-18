"""Connectors must mirror the source system's permissions, never widen them."""
from datetime import datetime, timezone

import httpx
import pytest

from app import knowledge
from app.connectors.base import SyncStats
from app.sync import run_gdrive, run_slack

GDOC = "application/vnd.google-apps.document"


def forbidden():
    return httpx.HTTPStatusError("403", request=httpx.Request("GET", "https://x"), response=httpx.Response(403))


class FakeDrive:
    def __init__(self):
        self.files = {}  # id -> (name, mime, modified, text, permissions)
        self.groups = {"eng@acme.test": {"alice@acme.test"}}
        self.reads = 0
        self.broken_groups = False

    def add(self, fid, name, text, perms, mime=GDOC, modified="2026-12-01T00:00:00Z"):
        self.files[fid] = (name, mime, modified, text, perms)

    def list_files(self):
        for fid, (name, mime, modified, _, _) in self.files.items():
            yield {"id": fid, "name": name, "mimeType": mime, "modifiedTime": modified,
                   "webViewLink": f"https://docs.google.com/document/d/{fid}"}

    def list_permissions(self, fid):
        perms = self.files[fid][4]
        if perms == "DENIED":
            raise forbidden()
        return perms

    def read_text(self, f):
        self.reads += 1
        return self.files[f["id"]][3]

    def group_members(self, group):
        if self.broken_groups:
            raise forbidden()
        return self.groups.get(group, set())


def user(email): return {"type": "user", "role": "reader", "emailAddress": email}
def group(email): return {"type": "group", "role": "reader", "emailAddress": email}
def domain(d, discoverable): return {"type": "domain", "role": "reader", "domain": d, "allowFileDiscovery": discoverable}
ANYONE_WITH_LINK = {"type": "anyone", "role": "reader", "allowFileDiscovery": False}


@pytest.fixture()
def drive(conn):
    d = FakeDrive()
    d.add("f1", "Bob private comp notes", "wombat-alpha compensation review", [user("Bob@acme.test")])
    d.add("f2", "Eng design doc", "wombat-beta architecture", [group("eng@acme.test")])
    d.add("f3", "Company holiday calendar", "wombat-gamma holidays", [domain("acme.test", True)])
    d.add("f4", "Link-shared draft", "wombat-delta draft", [domain("acme.test", False), ANYONE_WITH_LINK])
    d.add("f5", "Partner shared", "wombat-epsilon partner", [domain("partner.test", True), user("carol@acme.test")])
    d.add("f6", "Budget.xlsx", "wombat-zeta", [domain("acme.test", True)], mime="application/vnd.ms-excel")
    d.add("f7", "Unknown sharing", "wombat-eta", "DENIED")
    yield d
    for row in conn.execute("SELECT id FROM documents WHERE connector IN ('gdrive','slack','confluence')").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM external_group_members")
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def can_find(conn, who, name, term):
    return bool(knowledge.search(conn, who(name), term))


def test_drive_permissions_are_mirrored(conn, who, drive):
    stats = SyncStats()
    run_gdrive(conn, drive, stats)
    readers = lambda term: {u for u in ["alice", "bob", "carol", "dave", "erin", "admin"] if can_find(conn, who, u, term)}
    assert readers("wombat-alpha") == {"bob"}                                   # shared with one person
    assert readers("wombat-beta") == {"alice"}                                  # Google Group members only
    assert readers("wombat-gamma") == {"alice", "bob", "carol", "dave", "erin", "admin"}  # whole company
    assert readers("wombat-delta") == set()                                     # link-only is not "everyone"
    assert readers("wombat-epsilon") == {"carol"}                               # outside domain grant ignored
    assert readers("wombat-zeta") == readers("wombat-eta") == set()             # unsupported type / unreadable sharing
    assert stats.added == 5 and stats.skipped == 2
    hit = knowledge.search(conn, who("bob"), "wombat-alpha")[0]
    assert hit["url"] == "https://docs.google.com/document/d/f1" and hit["connector"] == "gdrive"


def test_drive_resync_picks_up_permission_and_content_changes(conn, who, drive):
    run_gdrive(conn, drive, SyncStats())
    reads = drive.reads
    # Unshare from Bob and share with Erin, without touching the content.
    drive.files["f1"] = (*drive.files["f1"][:4], [user("erin@acme.test")])
    drive.groups["eng@acme.test"] = set()        # Alice leaves the group
    del drive.files["f3"]                        # file deleted at the source
    drive.add("f5", "Partner shared", "wombat-theta rewritten", [user("carol@acme.test")], modified="2026-12-09T00:00:00Z")
    stats = SyncStats()
    run_gdrive(conn, drive, stats)
    assert not can_find(conn, who, "bob", "wombat-alpha") and can_find(conn, who, "erin", "wombat-alpha")
    assert not can_find(conn, who, "alice", "wombat-beta")
    assert not can_find(conn, who, "dave", "wombat-gamma")
    assert can_find(conn, who, "carol", "wombat-theta") and not can_find(conn, who, "carol", "wombat-epsilon")
    assert drive.reads == reads + 1  # only the changed file was downloaded again
    assert (stats.updated, stats.removed, stats.unchanged) == (1, 1, 3)


def test_group_lookup_failure_fails_closed(conn, who, drive):
    drive.broken_groups = True
    stats = SyncStats()
    run_gdrive(conn, drive, stats)
    assert not can_find(conn, who, "alice", "wombat-beta")
    assert any("eng@acme.test" in n for n in stats.notes)


def test_stale_connector_content_is_hidden(conn, who, drive):
    run_gdrive(conn, drive, SyncStats())
    assert can_find(conn, who, "bob", "wombat-alpha")
    conn.execute("UPDATE documents SET synced_at = datetime('now', '-3 days') WHERE connector = 'gdrive'")
    conn.commit()
    assert not can_find(conn, who, "bob", "wombat-alpha")  # permissions not re-checked recently
    assert can_find(conn, who, "bob", "salary bands")      # hand-added documents are unaffected


def test_failed_sync_deletes_nothing(conn, who, drive):
    run_gdrive(conn, drive, SyncStats())
    def boom(): raise httpx.ConnectError("network down")
    drive.list_files = boom
    with pytest.raises(httpx.ConnectError):
        run_gdrive(conn, drive, SyncStats())
    assert can_find(conn, who, "bob", "wombat-alpha")


def test_synced_documents_cannot_be_deleted_here(client, conn, login, drive):
    run_gdrive(conn, drive, SyncStats())
    doc = conn.execute("SELECT id FROM documents WHERE external_id = 'gdrive:f3'").fetchone()["id"]
    assert client.delete(f"/api/documents/{doc}", headers=login("admin")).status_code == 400


# ---------- Slack ----------

class FakeSlack:
    def __init__(self):
        self.private_members = ["U1", "U2", "UBOT"]
        ts = lambda h: str(datetime(2026, 12, 15, h, 0, tzinfo=timezone.utc).timestamp())
        self.msgs = {
            "C1": [{"ts": ts(9), "user": "U3", "text": "Launch is <https://acme.test/plan|planned> for March, ask <@U1> quokka-public"},
                   {"ts": ts(10), "user": "U1", "subtype": "channel_join", "text": "joined"}],
            "G1": [{"ts": ts(11), "user": "U2", "text": "quokka-private comp cycle opens Monday", "reply_count": 1},
                   {"ts": ts(12), "user": "U1", "text": "deploy key is sk-abcdefghijklmnopqrstuvwxyz123456"}],
            "D1": [{"ts": ts(13), "user": "U1", "text": "quokka-dm secret"}],
        }

    def workspace_url(self): return "https://acme.slack.com/"
    def users(self):
        return [{"id": "U1", "profile": {"real_name": "Alice Chen", "email": "alice@acme.test"}},
                {"id": "U2", "profile": {"real_name": "Bob Okafor", "email": "Bob@acme.test"}},
                {"id": "U3", "profile": {"real_name": "Erin Walsh", "email": "erin@acme.test"}},
                {"id": "UBOT", "is_bot": True, "profile": {"real_name": "Brain Bot"}}]
    def channels(self):
        return [{"id": "C1", "name": "general", "is_private": False},
                {"id": "G1", "name": "people-private", "is_private": True},
                {"id": "D1", "name": "dm", "is_im": True}]
    def members(self, cid): return self.private_members
    def history(self, cid, oldest): return list(self.msgs[cid])
    def replies(self, cid, ts): return [{"ts": str(float(ts) + 60), "user": "U1", "text": "quokka-reply noted"}]


@pytest.fixture()
def slack_api(conn, monkeypatch):
    import app.connectors.slack as slack_mod
    real_collect = slack_mod.collect
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    monkeypatch.setattr(slack_mod, "collect", lambda api, stats: real_collect(api, stats, now=now))
    yield FakeSlack()
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'slack'").fetchall():
        knowledge.delete_document(conn, row["id"])


def test_slack_channel_access_is_mirrored(conn, who, slack_api):
    run_slack(conn, slack_api, SyncStats())
    readers = lambda term: {u for u in ["alice", "bob", "carol", "dave", "erin"] if can_find(conn, who, u, term)}
    assert readers("quokka-public") == {"alice", "bob", "carol", "dave", "erin"}
    assert readers("quokka-private") == readers("quokka-reply") == {"alice", "bob"}  # members only, threads included
    assert readers("quokka-dm") == set()                                             # DMs are never indexed
    public = knowledge.search(conn, who("erin"), "quokka-public")[0]
    assert "planned (https://acme.test/plan)" in public["text"] and "@Alice Chen" in public["text"]
    assert "joined" not in public["text"] and public["title"] == "Slack #general on 2026-12-15"
    private = knowledge.search(conn, who("bob"), "deploy key")[0]
    assert "sk-abc" not in private["text"] and "[REDACTED API key]" in private["text"]


def test_leaving_a_private_channel_revokes_access(conn, who, slack_api):
    run_slack(conn, slack_api, SyncStats())
    slack_api.private_members = ["U2", "UBOT"]  # Alice leaves
    stats = SyncStats()
    run_slack(conn, slack_api, stats)
    assert not can_find(conn, who, "alice", "quokka-private") and can_find(conn, who, "bob", "quokka-private")
    assert stats.unchanged == 2 and stats.updated == 0  # access changed without re-indexing content


def test_bot_removed_from_channel_removes_its_content(conn, who, slack_api):
    run_slack(conn, slack_api, SyncStats())
    slack_api.channels = lambda: [{"id": "C1", "name": "general", "is_private": False}]
    run_slack(conn, slack_api, SyncStats())
    assert not can_find(conn, who, "bob", "quokka-private") and can_find(conn, who, "bob", "quokka-public")


def test_connector_status_endpoint(client, login):
    assert client.get("/api/admin/connectors", headers=login("alice")).status_code == 403
    data = client.get("/api/admin/connectors", headers=login("admin")).json()
    assert [c["name"] for c in data["connectors"]] == ["gdrive", "slack", "confluence", "notion", "jira", "github", "linear", "msteams", "sharepoint", "servicenow", "email"]
    assert all(c["configured"] is False for c in data["connectors"])
    assert client.post("/api/admin/connectors/slack/sync", headers=login("admin")).status_code == 400


def test_failed_syncs_are_retried_sooner_than_the_normal_interval(monkeypatch):
    import dataclasses

    from app import config, sync

    monkeypatch.setattr(sync, "settings", dataclasses.replace(config.settings, sync_interval_minutes=60))
    assert sync.next_delay(0) == 3600
    assert [sync.next_delay(n) for n in (1, 2, 3, 9)] == [60, 300, 900, 900]
    monkeypatch.setattr(sync, "settings", dataclasses.replace(config.settings, sync_interval_minutes=2))
    assert sync.next_delay(3) == 120   # never slower than the normal interval
