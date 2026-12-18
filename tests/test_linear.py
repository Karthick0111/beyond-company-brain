"""Linear: readers follow the issue's team; guests only see teams they were added to."""
import dataclasses
from datetime import datetime, timezone

import pytest

from app import config, knowledge
from app.connectors import linear
from app.connectors.base import SyncStats, apply_sync, replace_group_members
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


def user(name, guest=False, active=True):
    return {"email": f"{name.capitalize()}@acme.test", "active": active, "guest": guest}


class FakeLinear:
    def __init__(self):
        # Erin is a guest; Carol's account is deactivated.
        self.people = [user("alice"), user("bob"), user("dave"), user("erin", guest=True), user("carol", active=False)]
        self.team_defs = {"t-eng": ("ENG", False, ["alice", "erin", "carol"]), "t-sec": ("SEC", True, ["dave", "carol"]),
                          "t-ops": ("OPS", False, ["bob"]), "t-bad": ("BAD", True, None)}
        self.issue_defs = {
            "i1": ("t-eng", "ENG-1", "bilby-public-eng flaky test"), "i2": ("t-sec", "SEC-1", "bilby-private breach report"),
            "i3": ("t-ops", "OPS-1", "bilby-public-ops rotation"), "i4": ("t-bad", "BAD-1", "bilby-unreadable"),
        }
        self.updated = {i: "2026-12-01T00:00:00Z" for i in self.issue_defs}
        self.comment_at = {"i1": "2026-12-01T05:00:00Z"}
        self.reads = 0
        self.asked = None

    def users(self):
        return self.people

    def teams(self):
        return [{"id": i, "key": k, "name": k, "private": p} for i, (k, p, _) in self.team_defs.items()]

    def team_members(self, team_id):
        names = self.team_defs[team_id][2]
        if names is None:
            raise forbidden()
        return [next(p for p in self.people if p["email"].lower().startswith(n)) for n in names]

    def issues(self, since, team_ids):
        self.asked = (since, team_ids)
        return [{"id": i, "identifier": ident, "title": "T " + ident, "url": f"https://linear.app/acme/issue/{ident}",
                 "updatedAt": self.updated[i], "team": {"id": t}, "state": {"name": "In Progress"},
                 "assignee": {"email": "Alice@acme.test"} if i == "i1" else None,
                 "comments": {"nodes": [{"updatedAt": self.comment_at[i]}] if i in self.comment_at else []}}
                for i, (t, ident, _) in self.issue_defs.items()]   # deliberately ignores team_ids

    def issue(self, issue_id):
        self.reads += 1
        return {"description": self.issue_defs[issue_id][2], "state": {"name": "In Progress"}, "priorityLabel": "High",
                "labels": {"nodes": [{"name": "bug"}]},
                "comments": {"nodes": [{"body": "bilby-comment retried", "createdAt": "2026-12-01T05:00:00Z", "user": {"name": "Bob"}}]
                             if issue_id == "i1" else []}}


@pytest.fixture()
def lin(conn, monkeypatch):
    api = FakeLinear()
    api.configure = lambda **c: monkeypatch.setattr(linear, "settings", dataclasses.replace(config.settings, **c))
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'linear'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM external_group_members")
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats, groups = SyncStats(), {}
    apply_sync(conn, linear.NAME, linear.collect(api, stats, groups, now=NOW), stats)
    replace_group_members(conn, groups)
    return stats


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_team_access_is_mirrored(conn, who, lin):
    stats = sync(conn, lin)
    assert readers(conn, who, "bilby-public-eng") == {"alice", "bob", "dave", "erin"}   # members + the guest added to ENG
    assert readers(conn, who, "bilby-comment") == {"alice", "bob", "dave", "erin"}
    assert readers(conn, who, "bilby-public-ops") == {"alice", "bob", "dave"}           # guest Erin is not in OPS
    assert readers(conn, who, "bilby-private") == {"dave"}                              # private team; Carol is deactivated
    assert readers(conn, who, "bilby-unreadable") == set()                              # members unreadable: team skipped
    assert stats.added == 3 and any("BAD" in n for n in stats.notes)
    assert lin.asked == ("2025-12-17T00:00:00Z", ["t-eng", "t-ops", "t-sec"])
    hit = knowledge.search(conn, who("dave"), "bilby-private")[0]
    assert hit["title"] == "SEC-1: T SEC-1" and hit["connector"] == "linear" and hit["url"].endswith("/SEC-1")


def test_changes_in_linear_apply_on_resync(conn, who, lin):
    sync(conn, lin)
    reads = lin.reads
    lin.team_defs["t-sec"] = ("SEC", True, ["alice"])                 # Dave leaves the private team, Alice joins
    lin.team_defs["t-ops"] = ("OPS", True, ["bob"])                   # OPS becomes private
    lin.people[1] = user("bob", active=False)                          # Bob is deactivated
    lin.comment_at["i3"] = "2026-12-09T00:00:00Z"                      # new comment only (issue timestamp unchanged)
    del lin.issue_defs["i1"]
    sync(conn, lin)
    assert readers(conn, who, "bilby-private") == {"alice"}
    assert readers(conn, who, "bilby-public-ops") == set()             # its only member is deactivated
    assert readers(conn, who, "bilby-public-eng") == set()             # issue gone
    assert lin.reads == reads + 1                                      # the commented issue was re-read


def test_team_filter(conn, who, lin):
    lin.configure(linear_teams=("sec",))
    sync(conn, lin)
    assert readers(conn, who, "bilby-private") == {"dave"} and readers(conn, who, "bilby-public-eng") == set()
    assert lin.asked[1] == ["t-sec"]
    lin.configure(linear_teams=("nope",))
    stats = sync(conn, lin)
    assert readers(conn, who, "bilby-private") == set() and any("No Linear teams" in n for n in stats.notes)


def test_issue_text():
    text = linear.issue_text(FakeLinear().issue("i1"))
    assert "Status: In Progress" in text and "Priority: High" in text and "Labels: bug" in text
    assert "bilby-public-eng" in text and "Bob (2026-12-01): bilby-comment retried" in text and "Assignee" not in text
