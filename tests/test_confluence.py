"""Confluence: space permission AND page restrictions (own and inherited) must all be honoured."""
import httpx
import pytest

from app import knowledge
from app.connectors import confluence
from app.connectors.base import SyncStats
from app.sync import run_confluence
from tests.test_connectors import can_find, forbidden

ACCOUNTS = {"a-alice": "alice@acme.test", "a-bob": "Bob@acme.test", "a-carol": "carol@acme.test",
            "a-dave": "dave@acme.test", "a-erin": "erin@acme.test", "a-ghost": ""}  # ghost hides their email
EVERYONE = ["alice", "bob", "carol", "dave", "erin"]


class FakeConfluence:
    site = "https://acme.atlassian.net"

    def __init__(self):
        self.groups = {"g-staff": ["a-alice", "a-bob", "a-carol", "a-dave", "a-erin", "a-ghost"],
                       "g-hr": ["a-bob", "a-dave"], "g-eng": ["a-alice"]}
        # space id -> (key, name, viewer users, viewer groups)
        self.space_defs = {"1": ("HR", "People Team", set(), {"g-hr"}),
                           "2": ("ENG", "Engineering", {"a-carol"}, {"g-staff"}),
                           "3": ("SEC", "Secret", None, None)}
        # page id -> (space id, title, parent id, storage body, restriction users, restriction groups)
        self.page_defs = {
            "10": ("1", "Leave policy", None, "<p>okapi-hr-open parental leave</p>", set(), set()),
            "20": ("2", "Eng home", None, "<h1>Welcome</h1><p>okapi-eng-open onboarding</p>", set(), set()),
            "21": ("2", "Incident reviews", "20", "<p>okapi-eng-restricted postmortems</p>", {"a-carol"}, {"g-eng"}),
            "22": ("2", "Review 2026-11", "21", "<p>okapi-eng-child database outage</p>", set(), set()),
            "23": ("2", "Private to Alice", "22", "<p>okapi-eng-grandchild notes</p>", {"a-alice", "a-erin"}, set()),
            "24": ("2", "Under a folder", "f-1", "<p>okapi-eng-folder plans</p>", set(), set()),
            "25": ("2", "Locked out", None, "<p>okapi-eng-unreadable</p>", "DENIED", None),
            "30": ("3", "Secret page", None, "<p>okapi-secret</p>", set(), set()),
        }
        self.versions = {pid: 1 for pid in self.page_defs}
        self.body_reads = 0
        self.broken_groups: set[str] = set()

    def spaces(self, keys=()):
        return [{"id": sid, "key": k, "name": n} for sid, (k, n, _, _) in self.space_defs.items()
                if not keys or k.lower() in keys]

    def space_viewers(self, space_id):
        _, _, users, groups = self.space_defs[space_id]
        if users is None:
            raise forbidden()
        return set(users), set(groups), []

    def pages(self, space_id):
        return [{"id": pid, "title": t, "parentId": parent, "version": {"number": self.versions[pid]},
                 "_links": {"webui": f"/spaces/X/pages/{pid}"}}
                for pid, (sid, t, parent, *_ ) in self.page_defs.items() if sid == space_id]

    def page_body(self, page_id):
        self.body_reads += 1
        return self.page_defs[page_id][3]

    def read_restrictions(self, page_id):
        users, groups = self.page_defs[page_id][4:6]
        if users == "DENIED":
            raise forbidden()
        return set(users), set(groups)

    def group_members(self, group_id):
        if group_id in self.broken_groups:
            raise forbidden()
        return {a: ACCOUNTS[a].lower() for a in self.groups[group_id]}

    def user_email(self, account_id):
        return ACCOUNTS[account_id].lower()


@pytest.fixture()
def wiki(conn):
    yield FakeConfluence()
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'confluence'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM external_group_members")
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def readers(conn, who, term):
    return {u for u in EVERYONE + ["admin"] if can_find(conn, who, u, term)}


def test_confluence_permissions_are_mirrored(conn, who, wiki):
    stats = SyncStats()
    run_confluence(conn, wiki, stats)
    assert readers(conn, who, "okapi-hr-open") == {"bob", "dave"}                 # space viewers (a group)
    assert readers(conn, who, "okapi-eng-open") == set(EVERYONE)                   # group + individually named viewer
    assert readers(conn, who, "okapi-eng-restricted") == {"alice", "carol"}        # restricted to a person and a group
    assert readers(conn, who, "okapi-eng-child") == {"alice", "carol"}             # inherits the parent's restriction
    assert readers(conn, who, "okapi-eng-grandchild") == {"alice"}                 # must pass BOTH layers (Erin fails the upper one)
    assert readers(conn, who, "okapi-eng-folder") == set()                         # parent is not a readable page: skipped
    assert readers(conn, who, "okapi-eng-unreadable") == set()                     # restrictions unreadable: skipped
    assert readers(conn, who, "okapi-secret") == set()                             # space viewers unreadable: skipped
    assert stats.added == 5 and stats.skipped == 2
    notes = "\n".join(stats.notes)
    assert "Space SEC" in notes and "hidden email" in notes
    hit = knowledge.search(conn, who("bob"), "okapi-hr-open")[0]
    assert hit["title"] == "Leave policy (People Team)" and hit["connector"] == "confluence"
    assert hit["url"] == "https://acme.atlassian.net/wiki/spaces/X/pages/10"


def test_restriction_cannot_widen_space_access(conn, who, wiki):
    # Erin is named on an HR page's restriction but cannot view the HR space at all.
    wiki.page_defs["11"] = ("1", "Comp review", None, "<p>okapi-hr-comp</p>", {"a-erin", "a-bob"}, set())
    wiki.versions["11"] = 1
    run_confluence(conn, wiki, SyncStats())
    assert readers(conn, who, "okapi-hr-comp") == {"bob"}


def test_changes_at_the_source_apply_on_resync(conn, who, wiki):
    run_confluence(conn, wiki, SyncStats())
    reads = wiki.body_reads
    wiki.groups["g-hr"] = ["a-dave"]                                  # Bob leaves the HR group
    d = wiki.page_defs["21"]; wiki.page_defs["21"] = (*d[:4], set(), set())   # restriction lifted
    d = wiki.page_defs["20"]; wiki.page_defs["20"] = (*d[:3], "<p>okapi-eng-rewritten</p>", *d[4:]); wiki.versions["20"] = 2
    del wiki.page_defs["10"]                                          # page deleted
    wiki.page_defs["12"] = ("1", "New HR page", None, "<p>okapi-hr-new</p>", set(), set()); wiki.versions["12"] = 1
    stats = SyncStats()
    run_confluence(conn, wiki, stats)
    assert readers(conn, who, "okapi-hr-new") == {"dave"}
    assert readers(conn, who, "okapi-hr-open") == set()
    assert readers(conn, who, "okapi-eng-restricted") == readers(conn, who, "okapi-eng-child") == set(EVERYONE)
    assert readers(conn, who, "okapi-eng-grandchild") == {"alice", "erin"}  # only its own restriction remains
    assert can_find(conn, who, "erin", "okapi-eng-rewritten") and not can_find(conn, who, "erin", "okapi-eng-open")
    assert wiki.body_reads == reads + 2  # only the edited page and the new page were fetched


def test_group_lookup_failure_fails_closed(conn, who, wiki):
    wiki.broken_groups = {"g-staff", "g-eng"}
    stats = SyncStats()
    run_confluence(conn, wiki, stats)
    assert readers(conn, who, "okapi-eng-open") == {"carol"}        # only the individually named viewer
    assert readers(conn, who, "okapi-eng-restricted") == {"carol"}
    assert readers(conn, who, "okapi-eng-grandchild") == set()
    assert any("g-staff" in n for n in stats.notes)


def test_space_filter(conn, who, wiki, monkeypatch):
    seen = []
    real = wiki.spaces
    monkeypatch.setattr(wiki, "spaces", lambda keys=(): seen.append(keys) or real(("hr",)))
    run_confluence(conn, wiki, SyncStats())
    assert readers(conn, who, "okapi-hr-open") == {"bob", "dave"} and readers(conn, who, "okapi-eng-open") == set()


def test_storage_format_to_text():
    storage = (
        '<h1>Runbook &amp; contacts</h1><p>Call the <strong>on-call</strong>&nbsp;lead.</p>'
        '<ul><li>Step one</li><li>Step two</li></ul>'
        '<table><tbody><tr><th>Tier</th><th>SLA</th></tr><tr><td>Gold</td><td>1h</td></tr></tbody></table>'
        '<ac:structured-macro ac:name="code"><ac:parameter ac:name="language">bash</ac:parameter>'
        '<ac:plain-text-body><![CDATA[fleetctl status]]></ac:plain-text-body></ac:structured-macro>'
        '<script>alert(1)</script>'
    )
    text = confluence.storage_to_text(storage)
    assert "Runbook & contacts" in text and "Call the on-call lead." in text
    assert "- Step one" in text and "Tier | SLA" in text and "Gold | 1h" in text
    assert "fleetctl status" in text
    assert "bash" not in text and "alert" not in text and "<" not in text
