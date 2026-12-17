"""Microsoft Teams: channel conversations are readable only by the people the channel is shared with."""
import dataclasses
from datetime import datetime, timezone

import pytest

from app import config, knowledge
from app.connectors import msteams
from app.connectors.base import SyncStats, apply_sync, replace_group_members
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}
NOW = datetime(2026, 12, 17, 12, tzinfo=timezone.utc)


def people(*names):
    return [{"email": f"{n.capitalize()}@acme.test", "roles": []} for n in names] + [{"email": None, "displayName": "No mail"}]


def msg(mid, when, text, who="Alice", html=False, **extra):
    return {"id": mid, "messageType": "message", "createdDateTime": when, "lastModifiedDateTime": extra.pop("modified", when),
            "from": {"user": {"displayName": who}}, "body": {"contentType": "html" if html else "text", "content": text}, **extra}


class FakeTeams:
    def __init__(self):
        self.team_defs = {"t1": ("Engineering", ["alice", "bob"]), "t2": ("Leadership", ["dave"]), "t3": ("Broken", None)}
        self.channel_defs = {  # team -> [(id, name, type, direct members, all members)]
            "t1": [("c-gen", "General", "standard", None, None),
                   ("c-priv", "Incidents", "private", ["alice"], None),
                   ("c-shared", "Partners", "shared", ["bob"], ["bob", "erin"]),
                   ("c-locked", "Locked", "private", "DENIED", None)],
            "t2": [("c-lead", "General", "standard", None, None)],
            "t3": [("c-broken", "General", "standard", None, None)],
        }
        self.msgs = {
            "c-gen": [msg("m1", "2026-12-15T09:00:00Z", "<p>dingo-general <b>deploy</b> at noon</p>", html=True),
                      msg("m2", "2026-12-16T10:00:00Z", "dingo-second-day"),
                      msg("m3", "2026-12-15T11:00:00Z", "", messageType="systemEventMessage"),
                      msg("m4", "2026-12-15T12:00:00Z", "dingo-deleted", deletedDateTime="2026-12-15T13:00:00Z"),
                      msg("m5", "2026-10-01T12:00:00Z", "dingo-too-old")],
            "c-priv": [msg("m6", "2026-12-15T09:00:00Z", "dingo-private outage")],
            "c-shared": [msg("m7", "2026-12-15T09:00:00Z", "dingo-shared contract", subject="Renewal")],
            "c-locked": [msg("m8", "2026-12-15T09:00:00Z", "dingo-locked")],
            "c-lead": [msg("m9", "2026-12-15T09:00:00Z", "dingo-leadership layoffs")],
            "c-broken": [msg("m10", "2026-12-15T09:00:00Z", "dingo-broken")],
        }
        self.reply_defs = {"m1": [msg("r1", "2026-12-15T09:30:00Z", "dingo-reply ack", who="Bob")]}

    def teams(self):
        return [{"id": t, "displayName": n} for t, (n, _) in self.team_defs.items()]

    def channels(self, tid):
        return [{"id": c, "displayName": n, "membershipType": k, "webUrl": f"https://teams.microsoft.com/l/channel/{c}"}
                for c, n, k, _, _ in self.channel_defs[tid]]

    def team_members(self, tid):
        if self.team_defs[tid][1] is None:
            raise forbidden()
        return people(*self.team_defs[tid][1])

    def channel_members(self, tid, cid, everyone=False):
        _, _, _, direct, full = next(c for c in self.channel_defs[tid] if c[0] == cid)
        if direct == "DENIED":
            raise forbidden()
        return people(*(full if everyone else direct))

    def messages(self, tid, cid, since):
        return self.msgs[cid]

    def replies(self, tid, cid, mid):
        return self.reply_defs.get(mid, [])


@pytest.fixture()
def tms(conn, monkeypatch):
    api = FakeTeams()
    api.configure = lambda **c: monkeypatch.setattr(msteams, "settings", dataclasses.replace(config.settings, **c))
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'msteams'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM external_group_members")
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats, groups = SyncStats(), {}
    apply_sync(conn, msteams.NAME, msteams.collect(api, stats, groups, now=NOW), stats)
    replace_group_members(conn, groups)
    return stats


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_channel_membership_is_mirrored(conn, who, tms):
    stats = sync(conn, tms)
    assert readers(conn, who, "dingo-general") == {"alice", "bob"}          # standard channel: the team's members
    assert readers(conn, who, "dingo-reply") == {"alice", "bob"}
    assert readers(conn, who, "dingo-private") == {"alice"}                 # private channel: its own members
    assert readers(conn, who, "dingo-shared") == {"bob", "erin"}            # shared channel: everyone it is shared with
    assert readers(conn, who, "dingo-leadership") == {"dave"}
    for hidden in ("dingo-locked", "dingo-broken", "dingo-deleted", "dingo-too-old"):
        assert readers(conn, who, hidden) == set(), hidden
    assert stats.skipped == 1 and any("Broken" in n for n in stats.notes)
    hits = knowledge.search(conn, who("alice"), "dingo-general")
    assert hits[0]["title"] == "Teams Engineering / General on 2026-12-15" and hits[0]["connector"] == "msteams"
    doc = knowledge.get_document(conn, who("alice"), hits[0]["doc_id"])
    assert "[09:00] Alice: dingo-general deploy at noon" in doc["body"] and "    [09:30] Bob: dingo-reply ack" in doc["body"]
    assert "<p>" not in doc["body"]
    assert knowledge.search(conn, who("bob"), "dingo-second-day")[0]["title"].endswith("2026-12-16")
    assert "Renewal: dingo-shared" in knowledge.get_document(conn, who("bob"), knowledge.search(conn, who("bob"), "dingo-shared")[0]["doc_id"])["body"]


def test_changes_in_teams_apply_on_resync(conn, who, tms):
    sync(conn, tms)
    tms.team_defs["t1"] = ("Engineering", ["bob", "carol"])                 # Alice leaves the team, Carol joins
    tms.channel_defs["t1"][1] = ("c-priv", "Incidents", "private", ["bob"], None)
    tms.msgs["c-lead"] = []                                                 # messages deleted
    tms.reply_defs["m2"] = [msg("r2", "2026-12-16T11:00:00Z", "dingo-late-reply")]
    sync(conn, tms)
    assert readers(conn, who, "dingo-general") == {"bob", "carol"}
    assert readers(conn, who, "dingo-late-reply") == {"bob", "carol"}
    assert readers(conn, who, "dingo-private") == {"bob"}
    assert readers(conn, who, "dingo-leadership") == set()


def test_team_filter(conn, who, tms):
    tms.configure(msteams_teams=("leadership",))
    sync(conn, tms)
    assert readers(conn, who, "dingo-leadership") == {"dave"} and readers(conn, who, "dingo-general") == set()
