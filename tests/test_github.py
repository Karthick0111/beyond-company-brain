"""GitHub: readers follow the repository, and only for logins matched to a work email."""
import dataclasses
from datetime import datetime, timezone

import httpx
import pytest

from app import config, knowledge
from app.connectors import github
from app.connectors.base import SyncStats
from app.sync import _RUNNERS
from tests.test_connectors import can_find, forbidden

EVERYONE = {"alice", "bob", "carol", "dave", "erin"}
NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


class FakeGitHub:
    def __init__(self):
        self.repo_defs = {  # name -> (id, visibility, collaborators)
            "platform": (1, "private", {"alice-gh", "carol-gh", "stranger", "ext-contractor"}),
            "handbook": (2, "internal", {"dave-gh"}),
            "oss-sdk": (3, "public", set()),
            "vault": (4, "private", None),  # access list unreadable
        }
        self.members = {"alice-gh", "bob-gh", "dave-gh", "stranger"}
        self.saml = {"alice-gh": {"alice@acme.test"}, "dave-gh": {"dave@acme.test"}}
        self.verified = {"bob-gh": {"bob@acme.test"}, "alice-gh": {"someone-else@acme.test"}, "stranger": set()}
        self.issue_defs = {
            "platform": [{"number": 7, "title": "Outage", "body": "wallaby-private-issue root cause", "state": "closed",
                          "updated_at": "2026-12-01T00:00:00Z", "comments": 1, "user": {"login": "alice-gh"},
                          "labels": [{"name": "incident"}], "html_url": "https://github.com/acme/platform/issues/7"},
                         {"number": 8, "title": "Add cache", "body": "wallaby-private-pr", "state": "open", "pull_request": {},
                          "updated_at": "2026-12-02T00:00:00Z", "comments": 0, "html_url": "https://github.com/acme/platform/pull/8"}],
            "handbook": [], "oss-sdk": [{"number": 1, "title": "Docs typo", "body": "wallaby-public-issue", "state": "open",
                                         "updated_at": "2026-12-03T00:00:00Z", "comments": 0, "html_url": "u"}],
            "vault": [{"number": 1, "title": "Keys", "body": "wallaby-vault", "updated_at": "x", "comments": 0}],
        }
        self.files = {"platform": {"README.md": "wallaby-private-readme deploy steps", "docs/arch.md": "wallaby-private-arch"},
                      "handbook": {"README.md": "wallaby-internal-handbook"}, "oss-sdk": {}, "vault": {"README.md": "wallaby-vault-readme"}}
        self.shas = {}
        self.reads = 0
        self.fail_lookups = False
        self.since = None

    def repos(self):
        return [{"id": i, "name": n, "full_name": f"acme/{n}", "visibility": v, "private": v != "public",
                 "default_branch": "main", "html_url": f"https://github.com/acme/{n}"} for n, (i, v, _) in self.repo_defs.items()]

    def collaborators(self, full):
        logins = self.repo_defs[full.split("/")[1]][2]
        if logins is None:
            raise forbidden()
        return set(logins)

    def org_members(self):
        return set(self.members)

    def saml_emails(self):
        if self.fail_lookups:
            raise forbidden()
        return self.saml

    def verified_domain_emails(self):
        if self.fail_lookups:
            raise forbidden()
        return self.verified

    def issues(self, full, since):
        self.since = since
        return self.issue_defs[full.split("/")[1]]

    def issue_comments(self, full, number):
        return [{"user": {"login": "carol-gh"}, "created_at": "2026-12-01T09:00:00Z", "body": "wallaby-comment fixed in v2"}]

    def markdown_files(self, full, branch):
        name = full.split("/")[1]
        return [(p, self.shas.get((name, p), "sha1")) for p in self.files[name]], False

    def file_text(self, full, path, ref):
        self.reads += 1
        return self.files[full.split("/")[1]][path]


@pytest.fixture()
def hub(conn, monkeypatch):
    def configure(**changes):
        monkeypatch.setattr(github, "settings", dataclasses.replace(config.settings, **changes))
    configure(github_user_map="Carol-GH = carol@acme.test; @ext-contractor=erin@acme.test, broken-entry")
    api = FakeGitHub()
    api.configure = configure
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'github'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats = SyncStats()
    knowledge_before = None
    from app.connectors.base import apply_sync
    apply_sync(conn, github.NAME, github.collect(api, stats, now=NOW), stats)
    return stats


def readers(conn, who, term):
    return {u for u in list(EVERYONE) + ["admin"] if can_find(conn, who, u, term)}


def test_repository_access_is_mirrored(conn, who, hub):
    stats = sync(conn, hub)
    private = {"alice", "carol", "erin"}   # alice via SSO identity, carol and erin (a contractor's login) via the map
    for term in ("wallaby-private-issue", "wallaby-private-pr", "wallaby-private-readme", "wallaby-private-arch", "wallaby-comment"):
        assert readers(conn, who, term) == private, term
    assert readers(conn, who, "wallaby-internal-handbook") == {"alice", "bob", "dave"}   # org members + collaborators
    assert readers(conn, who, "wallaby-public-issue") == EVERYONE | {"admin"}
    assert readers(conn, who, "wallaby-vault") == readers(conn, who, "wallaby-vault-readme") == set()
    notes = "\n".join(stats.notes)
    assert "acme/vault" in notes and "stranger" in notes and "broken-entry" in notes
    assert "someone-else" not in notes
    assert not can_find(conn, who, "alice", "someone-else")
    assert hub.since == "2025-12-17T00:00:00Z"
    hit = knowledge.search(conn, who("carol"), "wallaby-private-pr")[0]
    assert hit["title"] == "platform#8: Add cache (PR)" and hit["connector"] == "github"
    hit = knowledge.search(conn, who("carol"), "wallaby-private-arch")[0]
    assert hit["url"] == "https://github.com/acme/platform/blob/main/docs/arch.md"


def test_unmatched_logins_get_nothing(conn, who, hub):
    hub.configure(github_user_map="")
    hub.fail_lookups = True                      # no SSO, no verified domains, no map
    stats = sync(conn, hub)
    assert readers(conn, who, "wallaby-private-issue") == set()
    assert readers(conn, who, "wallaby-internal-handbook") == set()
    assert readers(conn, who, "wallaby-public-issue") == EVERYONE | {"admin"}
    assert any("CB_GITHUB_USER_MAP" in n for n in stats.notes)


def test_changes_on_github_apply_on_resync(conn, who, hub):
    sync(conn, hub)
    reads = hub.reads
    i, v, logins = hub.repo_defs["platform"]; hub.repo_defs["platform"] = (i, v, logins - {"carol-gh"})   # Carol removed
    i, _, logins = hub.repo_defs["oss-sdk"]; hub.repo_defs["oss-sdk"] = (i, "private", {"dave-gh"})         # made private
    hub.files["platform"]["README.md"] = "wallaby-rewritten"; hub.shas[("platform", "README.md")] = "sha2"
    del hub.files["platform"]["docs/arch.md"]
    sync(conn, hub)
    assert readers(conn, who, "wallaby-private-issue") == {"alice", "erin"}
    assert readers(conn, who, "wallaby-public-issue") == {"dave"}
    assert readers(conn, who, "wallaby-rewritten") == {"alice", "erin"}
    assert readers(conn, who, "wallaby-private-readme") == readers(conn, who, "wallaby-private-arch") == set()
    assert hub.reads == reads + 1


def test_repo_filter_and_registration(conn, who, hub):
    hub.configure(github_repos=("Handbook",), github_user_map="")
    sync(conn, hub)
    assert readers(conn, who, "wallaby-internal-handbook") == {"alice", "bob", "dave"}
    assert readers(conn, who, "wallaby-public-issue") == set()
    assert github.NAME in _RUNNERS


def test_user_map_parsing():
    stats = SyncStats()
    parsed = github.parse_user_map("a=a@x.io, @B = b@x.io ;\n c=not-an-email, =d@x.io", stats)
    assert parsed == {"a": {"a@x.io"}, "b": {"b@x.io"}} and len(stats.notes) == 2
