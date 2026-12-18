"""Jira: readers of an issue are exactly the people Jira says can browse it."""
import dataclasses

import pytest

from app import config, knowledge
from app.connectors import jira
from app.connectors.base import SyncStats
from app.sync import run_jira
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}


def doc(*paragraphs):
    return {"type": "doc", "content": [{"type": "paragraph", "content": [{"type": "text", "text": p}]} for p in paragraphs]}


class FakeJira:
    site = "https://acme.atlassian.net"

    def __init__(self):
        self.accounts = {f"{n}@acme.test": f"acc-{n}" for n in EVERYONE - {"erin"}}  # Erin has no Jira account
        self.issues, self.can_browse = {}, {}
        self.add(101, "ENG-1", "Fix login", "numbat-open login bug", {"alice", "bob", "carol", "dave"})
        self.add(102, "ENG-2", "Security hole", "numbat-secured exploit details", {"alice"})        # security level
        self.add(103, "HR-1", "Complaint", "numbat-hr grievance", {"bob", "dave"})
        self.add(104, "HR-2", "Nobody", "numbat-nobody", set())
        self.issues[101]["fields"]["comment"] = {"comments": [
            {"author": {"displayName": "Bob"}, "created": "2026-12-01T10:00:00", "body": doc("numbat-comment looks good")},
            {"author": {"displayName": "Dave"}, "created": "2026-12-02T10:00:00", "body": doc("numbat-private legal view"),
             "visibility": {"type": "role", "value": "Administrators"}},
        ]}
        self.body_reads = 0
        self.fail_for: set[str] = set()
        self.check_calls: list[int] = []
        self.jql = None

    def add(self, issue_id, key, summary, text, viewers):
        self.issues[issue_id] = {"id": str(issue_id), "key": key, "fields": {
            "summary": summary, "updated": "2026-12-01T00:00:00.000+0000", "description": doc(text),
            "status": {"name": "Open"}, "issuetype": {"name": "Bug"}, "labels": ["numbat-label"]}}
        self.can_browse[issue_id] = {f"acc-{v}" for v in viewers}

    def search(self, jql):
        self.jql = jql
        return [{"id": i["id"], "key": i["key"], "fields": {k: i["fields"][k] for k in jira.LIST_FIELDS if k in i["fields"]}}
                for i in self.issues.values()]

    def issue(self, issue_id):
        self.body_reads += 1
        return self.issues[int(issue_id)]

    def find_account(self, email):
        return self.accounts.get(email)

    def browsable(self, account_id, issue_ids):
        self.check_calls.append(len(issue_ids))
        if account_id in self.fail_for:
            raise forbidden()
        return {i for i in issue_ids if account_id in self.can_browse[i]} | {999999}  # plus an id we never asked about


@pytest.fixture()
def tracker(conn):
    yield FakeJira()
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'jira'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_jira_visibility_is_mirrored(conn, who, tracker):
    stats = SyncStats()
    run_jira(conn, tracker, stats)
    assert readers(conn, who, "numbat-open") == {"alice", "bob", "carol", "dave"}
    assert readers(conn, who, "numbat-secured") == {"alice"}            # security level: Jira's answer, not the project's
    assert readers(conn, who, "numbat-hr") == {"bob", "dave"}
    assert readers(conn, who, "numbat-nobody") == set()
    assert readers(conn, who, "numbat-comment") == {"alice", "bob", "carol", "dave"}
    assert readers(conn, who, "numbat-private") == set()                # restricted comment is never indexed
    assert stats.added == 3
    notes = "\n".join(stats.notes)
    assert "no Jira account" in notes and "1 Jira issue(s) were not indexed" in notes
    hit = knowledge.search(conn, who("alice"), "numbat-secured")[0]
    assert hit["title"] == "ENG-2: Security hole" and hit["url"] == "https://acme.atlassian.net/browse/ENG-2"
    assert hit["connector"] == "jira"


def test_failed_permission_check_grants_nothing(conn, who, tracker):
    tracker.fail_for = {"acc-alice", "acc-bob", "acc-carol", "acc-dave"}   # e.g. sync account is not a Jira admin
    stats = SyncStats()
    run_jira(conn, tracker, stats)
    assert stats.added == 0 and readers(conn, who, "numbat-open") == set()
    assert any("Administer Jira" in n for n in stats.notes)


def test_changes_in_jira_apply_on_resync(conn, who, tracker):
    run_jira(conn, tracker, SyncStats())
    reads = tracker.body_reads
    tracker.can_browse[101].discard("acc-carol")                         # Carol removed from the project
    tracker.can_browse[102].add("acc-dave")                              # Dave added to the security level
    tracker.accounts["erin@acme.test"] = "acc-erin"; tracker.can_browse[103].add("acc-erin")   # Erin gets an account
    tracker.issues[103]["fields"]["description"] = doc("numbat-rewritten"); tracker.issues[103]["fields"]["updated"] = "2026-12-05"
    del tracker.issues[101]["fields"]["comment"]
    tracker.fail_for = {"acc-bob"}                                       # Bob's check now errors: he loses access
    run_jira(conn, tracker, SyncStats())
    assert readers(conn, who, "numbat-open") == {"alice", "dave"}
    assert readers(conn, who, "numbat-secured") == {"alice", "dave"}
    assert readers(conn, who, "numbat-rewritten") == {"dave", "erin"} and readers(conn, who, "numbat-hr") == set()
    assert tracker.body_reads == reads + 1                               # only the edited issue was re-read
    del tracker.issues[102]
    run_jira(conn, tracker, SyncStats())
    assert readers(conn, who, "numbat-secured") == set()


def test_checks_are_batched(conn, tracker, monkeypatch):
    monkeypatch.setattr(jira, "CHECK_BATCH", 3)
    list(jira.collect(tracker, SyncStats(), ["alice@acme.test"]))
    assert tracker.check_calls == [3, 1]


def test_jql(monkeypatch):
    s = dataclasses.replace(config.settings, jira_projects=("eng", "hr"), jira_lookback_days=90, jira_jql="")
    monkeypatch.setattr(jira, "settings", s)
    assert jira.build_jql() == 'project in ("ENG", "HR") AND updated >= -90d ORDER BY updated DESC'
    monkeypatch.setattr(jira, "settings", dataclasses.replace(s, jira_jql="project = OPS"))
    assert jira.build_jql() == "project = OPS"


def test_issue_text():
    adf = {"type": "doc", "content": [
        {"type": "heading", "content": [{"type": "text", "text": "Steps"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": "Ask "}, {"type": "mention", "attrs": {"text": "@Alice"}},
                                          {"type": "hardBreak"}, {"type": "text", "text": "then retry"}]},
        {"type": "bulletList", "content": [{"type": "listItem", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "one"}]}]}]},
        {"type": "codeBlock", "content": [{"type": "text", "text": "fleetctl status"}]},
        {"type": "table", "content": [{"type": "tableRow", "content": [
            {"type": "tableCell", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Tier"}]}]},
            {"type": "tableCell", "content": [{"type": "paragraph", "content": [{"type": "text", "text": "Gold"}]}]}]}]},
        {"type": "mediaSingle", "content": [{"type": "media", "attrs": {"id": "secret-file-id"}}]},
    ]}
    text = jira.issue_text({"fields": {"description": adf, "status": {"name": "Done"}, "assignee": {"displayName": "Alice"},
                                       "labels": ["a", "b"], "parent": {"key": "ENG-9"}, "priority": None}})
    assert "Status: Done" in text and "Assignee: Alice" in text and "Labels: a, b" in text and "Parent: ENG-9" in text
    assert "Priority" not in text
    assert "Steps" in text and "Ask @Alice\nthen retry" in text and "- one" in text and "fleetctl status" in text
    assert "Tier" in text and "Gold" in text and "secret-file-id" not in text
    assert jira.adf_to_text("plain string") == "plain string" and jira.adf_to_text(None) == ""
