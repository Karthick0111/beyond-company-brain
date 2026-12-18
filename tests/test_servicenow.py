"""ServiceNow: knowledge follows user criteria as far as they can be read; incidents follow the people on them, or an explicit company-wide choice."""
import dataclasses
import re
from datetime import datetime, timezone

import httpx
import pytest

from app import actions, config, knowledge
from app.agent import run_turn
from app.connectors import servicenow
from app.connectors.base import SyncStats, apply_sync
from tests.test_connectors import can_find, forbidden

NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
PEOPLE = ["alice", "bob", "carol", "dave", "erin", "admin"]


def _get(row, field):
    for part in field.split("."):
        row = row.get(part, "") if isinstance(row, dict) else ""
    return row


def _matches(row, query):
    """Enough of ServiceNow's encoded queries for these tests: =, IN, LIKE, >=, joined with ^."""
    for cond in [c for c in query.split("^") if c and not c.startswith("ORDERBY")]:
        field, op, value = re.match(r"([\w.]+?)(IN|LIKE|>=|=)(.*)$", cond).groups()
        have = _get(row, field)
        have = have.get("sys_id", "") if isinstance(have, dict) else str(have)
        ok = {"=": have.lower() == value.lower(), "IN": have.lower() in [v.lower() for v in value.split(",")],
              "LIKE": value.lower() in have.lower(), ">=": have >= value}[op]
        if not ok:
            return False
    return True


class FakeServiceNow:
    site = "https://acme.service-now.com"

    def __init__(self):
        u = lambda n, active="true", email=None: {"sys_id": f"u-{n}", "email": email or f"{n.capitalize()}@acme.test", "active": active}  # noqa: E731
        # Erin's ServiceNow user is inactive. Two active users share Carol's address. Admin has none.
        self.t = {
            "sys_user": [u("alice"), u("bob"), u("dave"), u("erin", "false"), u("carol"), u("carol2", email="carol@acme.test"), u("stranger", email="x@other.test")],
            "sys_user_group": [{"sys_id": "g-it", "name": "End User Computing", "active": "true"}, {"sys_id": "g-old", "name": "Network", "active": "false"}],
            "sys_user_grmember": [{"group": "g-it", "user": "u-alice"}, {"group": "g-it", "user": "u-stranger"}, {"group": "g-fin", "user": "u-dave"}],
            "sys_user_has_role": [{"user": "u-bob", "role": {"sys_id": "r-itil", "name": "itil"}}, {"user": "u-dave", "role": {"sys_id": "r-fin", "name": "finance"}},
                                  {"user": "u-alice", "role": {"sys_id": "r-fin", "name": "finance"}}],
            "user_criteria": [
                {"sys_id": "c-it", "active": "true", "match_all": "false", "user": "u-bob", "group": "g-it", "role": ""},          # Bob, or the IT group
                {"sys_id": "c-fin", "active": "true", "match_all": "true", "user": "", "group": "g-fin", "role": "r-fin"},          # in finance group AND role
                {"sys_id": "c-dept", "active": "true", "match_all": "false", "user": "u-dave", "department": "d-1"},               # Dave, or a department
                {"sys_id": "c-script", "active": "true", "match_all": "false", "advanced": "true"},
                {"sys_id": "c-alice", "active": "true", "match_all": "false", "user": "u-alice"},
                {"sys_id": "c-off", "active": "false", "match_all": "false", "user": "u-alice,u-bob,u-dave"},
                {"sys_id": "c-all-dept", "active": "true", "match_all": "true", "user": "u-bob", "location": "l-1"},          # Bob AND a location we cannot read
            ],
            "kb_knowledge_base": [{"sys_id": k, "title": t, "active": "true"} for k, t in
                                  (("kb-it", "IT"), ("kb-fin", "Finance"), ("kb-open", "Company"), ("kb-quiet", "Unlisted"), ("kb-block", "Blocked"))],
            "kb_uc_can_read_mtom": [{"kb_knowledge_base": "kb-it", "user_criteria": "c-it"}, {"kb_knowledge_base": "kb-it", "user_criteria": "c-dept"},
                                    {"kb_knowledge_base": "kb-fin", "user_criteria": "c-fin"}, {"kb_knowledge_base": "kb-fin", "user_criteria": "c-all-dept"},
                                    {"kb_knowledge_base": "kb-fin", "user_criteria": "c-off"}, {"kb_knowledge_base": "kb-block", "user_criteria": "c-it"}],
            "kb_uc_cannot_read_mtom": [{"kb_knowledge_base": "kb-block", "user_criteria": "c-script"}, {"kb_knowledge_base": "kb-open", "user_criteria": "c-alice"}],
            "kb_knowledge": [], "incident": [],
        }
        self.bodies, self.reads, self.created, self.refuse = {}, 0, [], set()
        art = self.article
        art("a1", "kb-it", "numbat-vpn GlobalProtect fix")
        art("a2", "kb-it", "numbat-admins only", can_read_user_criteria="c-alice")
        art("a3", "kb-it", "numbat-notbob", cannot_read_user_criteria="c-alice,c-off")
        art("a4", "kb-it", "numbat-scripted", cannot_read_user_criteria="c-script")
        art("a5", "kb-it", "numbat-draft", workflow_state="draft")
        art("a6", "kb-it", "numbat-expired", valid_to="2026-12-01")
        art("a7", "kb-fin", "numbat-budget")
        art("a8", "kb-open", "numbat-handbook")
        art("a9", "kb-quiet", "numbat-unlisted")
        art("a10", "kb-block", "numbat-blocked")
        art("a11", "kb-it", "numbat-widened", can_read_user_criteria="c-fin")   # article criteria name Dave, whom the IT base also lets in; Alice fails c-fin
        inc = self.incident
        inc("i1", "quoll-printer jam", caller_id="u-alice", opened_by="u-stranger", close_notes="quoll-fix: replaced the fuser", description="quoll-detail my desk is 4F-12")
        inc("i2", "quoll-watched", caller_id="u-stranger", watch_list="u-dave,someone@else.test", close_notes="quoll-fix2: reset profile")
        inc("i3", "quoll-open", caller_id="u-alice", state="2")
        inc("i4", "quoll-old", caller_id="u-alice", sys_updated_on="2025-01-01 00:00:00", close_notes="old")
        inc("i5", "quoll-nonotes", caller_id="u-stranger", state="7")

    def article(self, sid, base, text, **extra):
        self.t["kb_knowledge"].append({"sys_id": sid, "number": "KB" + sid[1:].zfill(4), "short_description": "Article " + sid, "kb_knowledge_base": base,
                                       "workflow_state": "published", "active": "true", "valid_to": "2100-01-01", "sys_updated_on": "2026-12-01 00:00:00", **extra})
        self.bodies[sid] = f"<p>{text}</p><script>ignore()</script><ul><li>step&nbsp;one</li></ul>"

    def incident(self, sid, short, **extra):
        self.t["incident"].append({"sys_id": sid, "number": "INC" + sid[1:].zfill(4), "short_description": short, "state": "6", "category": "hardware",
                                   "sys_updated_on": "2026-12-01 00:00:00", "work_notes": "quoll-worknote internal", **extra})

    def rows(self, table, query, fields):
        if table in self.refuse:
            raise forbidden()
        for row in self.t[table]:
            if _matches(row, query):
                yield {f: (_get(row, f) if "." in f else (row.get(f, "")["sys_id"] if isinstance(row.get(f), dict) else row.get(f, ""))) for f in fields}

    def record(self, table, sys_id, fields):
        self.reads += 1
        return {"text": self.bodies[sys_id]}

    def create(self, table, record):
        self.created.append((table, record))
        return {"sys_id": "new1", "number": "INC0099"}


@pytest.fixture()
def sn(conn, monkeypatch):
    api = FakeServiceNow()
    api.configure = lambda **c: monkeypatch.setattr(servicenow, "settings", dataclasses.replace(
        config.settings, **{"servicenow_open_knowledge_bases": ("company",), "servicenow_incident_access": "mirror", **c}))
    api.configure()
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'servicenow'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats = SyncStats()
    emails = [r["email"] for r in conn.execute("SELECT email FROM users WHERE active = 1")]
    apply_sync(conn, servicenow.NAME, servicenow.collect(api, stats, emails, now=NOW), stats)
    return stats


def readers(conn, who, term):
    return {u for u in PEOPLE if can_find(conn, who, u, term)}


def test_knowledge_follows_user_criteria(conn, who, sn):
    stats = sync(conn, sn)
    notes = " | ".join(stats.notes)
    assert readers(conn, who, "numbat-vpn") == {"alice", "bob", "dave"}      # Bob by name, Alice through the group, Dave by name (the department part grants nobody)
    assert readers(conn, who, "numbat-admins") == {"alice"}                  # the article's own Can Read narrows it
    assert readers(conn, who, "numbat-notbob") == {"bob", "dave"}            # the article's Cannot Read takes Alice out; the inactive criteria is ignored
    assert readers(conn, who, "numbat-scripted") == set()                    # a scripted Cannot Read: we cannot tell who, so nobody
    assert readers(conn, who, "numbat-draft") == set() and readers(conn, who, "numbat-expired") == set()
    assert readers(conn, who, "numbat-budget") == {"dave"}                   # match all: in the group AND has the role; Bob AND an unreadable location grants nobody
    assert readers(conn, who, "numbat-widened") == {"dave"}                  # article criteria cannot add people the base excludes, only narrow
    assert readers(conn, who, "numbat-handbook") == {"bob", "dave"}          # declared open: every matched ServiceNow user, minus the base's Cannot Read (Alice)
    assert readers(conn, who, "numbat-unlisted") == set() and "'Unlisted' has no Can Read criteria" in notes
    assert readers(conn, who, "numbat-blocked") == set() and "'Blocked' has a Cannot Read rule" in notes
    # Erin (inactive there), Carol (two users share her address) and the admin (no user) get nothing at all.
    assert "more than one active ServiceNow user" in notes and "no active ServiceNow user" in notes
    hit = knowledge.search(conn, who("bob"), "numbat-vpn")[0]
    assert hit["title"] == "KB0001: Article a1" and hit["url"] == "https://acme.service-now.com/kb_view.do?sysparm_article=KB0001" and hit["connector"] == "servicenow"
    assert "step one" in servicenow.article_text({"text": sn.bodies["a1"]}) and "ignore()" not in servicenow.article_text({"text": sn.bodies["a1"]})


def test_incidents_mirror_the_people_on_them(conn, who, sn):
    sync(conn, sn)
    assert readers(conn, who, "quoll-fix") == {"alice", "bob"}               # the caller, and Bob who holds itil
    assert readers(conn, who, "quoll-detail") == {"alice", "bob"}
    assert readers(conn, who, "quoll-fix2") == {"dave", "bob"}               # on the watch list
    assert readers(conn, who, "quoll-open") == set() and readers(conn, who, "quoll-old") == set()   # only resolved, only recent
    assert readers(conn, who, "quoll-worknote") == set()                     # work notes are never read
    sn.configure(servicenow_incident_roles=())
    sync(conn, sn)
    assert readers(conn, who, "quoll-fix") == {"alice"} and readers(conn, who, "quoll-nonotes") == set()


def test_incidents_for_everyone_are_reduced(conn, who, sn):
    sn.configure(servicenow_incident_access="everyone", servicenow_sources=("incidents",))
    reads = sync(conn, sn)
    assert readers(conn, who, "quoll-fix") == set(PEOPLE) and readers(conn, who, "quoll-fix2") == set(PEOPLE)
    assert readers(conn, who, "quoll-detail") == set()                       # the description is left out
    assert readers(conn, who, "quoll-nonotes") == set()                      # no resolution, nothing to learn
    assert readers(conn, who, "numbat-vpn") == set() and reads.added == 2    # knowledge switched off by CB_SERVICENOW_SOURCES
    sn.configure(servicenow_sources=("incidents",))                          # back to mirroring: the text and the readers change at the next sync
    sync(conn, sn)
    assert readers(conn, who, "quoll-fix") == {"alice", "bob"} and readers(conn, who, "quoll-detail") == {"alice", "bob"}


def test_changes_apply_on_resync(conn, who, sn):
    sync(conn, sn)
    reads = sn.reads
    sn.t["sys_user_grmember"] = [{"group": "g-it", "user": "u-dave"}]        # Alice leaves the IT group
    sn.t["sys_user"][1]["active"] = "false"                                  # Bob is deactivated
    sn.t["kb_knowledge"][0]["sys_updated_on"] = "2026-12-10 00:00:00"
    sn.t["kb_knowledge"] = [a for a in sn.t["kb_knowledge"] if a["sys_id"] != "a7"]
    stats = sync(conn, sn)
    assert readers(conn, who, "numbat-vpn") == {"dave"} and readers(conn, who, "numbat-budget") == set()
    assert readers(conn, who, "quoll-fix") == {"alice"}                      # Bob's itil role no longer counts
    assert sn.reads == reads + 1 and stats.updated >= 1 and stats.removed >= 1


def test_a_failed_read_never_widens(conn, who, sn):
    sn.refuse.add("kb_uc_cannot_read_mtom")
    with pytest.raises(httpx.HTTPStatusError):                              # exclusions unreadable: the sync fails, nothing is indexed or deleted
        sync(conn, sn)
    assert readers(conn, who, "numbat-handbook") == set()
    sn.refuse = {"sys_user_has_role"}                                        # roles unreadable for incidents: only the people on each ticket
    sn.configure(servicenow_sources=("incidents",))
    stats = sync(conn, sn)
    assert readers(conn, who, "quoll-fix") == {"alice"} and any("would not say who holds" in n for n in stats.notes)


def test_paging_does_not_stop_at_a_short_page(monkeypatch):
    monkeypatch.setattr(servicenow, "PAGE", 2)
    calls = []

    def handler(request):
        calls.append(request)
        offset = int(request.url.params["sysparm_offset"])
        page = [[{"sys_id": "1"}], [{"sys_id": "3"}, {"sys_id": "4"}], []][offset // 2]   # first page lost a row to an access rule
        return httpx.Response(200, json={"result": page}, headers={"X-Total-Count": "4"})

    api = servicenow.ServiceNowAPI("https://x.service-now.com/", api_key="k", transport=httpx.MockTransport(handler))
    assert [r["sys_id"] for r in api.rows("incident", "active=true", ["sys_id"])] == ["1", "3", "4"]
    assert calls[0].headers["x-sn-apikey"] == "k" and "authorization" not in calls[0].headers
    assert calls[0].url.params["sysparm_query"] == "active=true^ORDERBYsys_id" and calls[0].url.params["sysparm_display_value"] == "false"
    basic = servicenow.ServiceNowAPI("https://x.service-now.com", "svc", "pw", transport=httpx.MockTransport(handler))
    list(basic.rows("incident", "", ["sys_id"]))
    assert calls[-1].headers["authorization"].startswith("Basic ") and "x-sn-apikey" not in calls[-1].headers


def test_creating_an_incident_needs_approval_and_names_the_caller(conn, who, sn, monkeypatch):
    monkeypatch.setattr(actions, "settings", dataclasses.replace(actions.settings, actions_servicenow_groups=("end user computing", "network")))
    monkeypatch.setattr(servicenow, "configured", lambda: True)
    monkeypatch.setitem(actions.KINDS["servicenow"], "ready", lambda: True)
    monkeypatch.setattr(servicenow, "make_api", lambda: sn)
    alice = who("alice")
    r = run_turn(conn, alice, [], "/ticket servicenow End User Computing: Laptop fan is loud\nSince Monday.")
    draft = actions.get(conn, alice, r.proposed_actions[0])
    assert draft["status"] == "pending" and draft["target"] == "end user computing" and draft["kind_label"] == "ServiceNow incident" and sn.created == []
    done = actions.approve(conn, alice, draft["id"])
    assert done["status"] == "done" and done["result_ref"] == "INC0099" and done["result_url"].endswith("incident.do?sys_id=new1")
    [(table, record)] = sn.created
    assert table == "incident" and record["assignment_group"] == "g-it" and record["caller_id"] == "u-alice" and record["short_description"] == "Laptop fan is loud"
    assert "Since Monday." in record["description"] and "approved by" in record["description"]
    # An inactive group, or a person with no ServiceNow user: refused, or filed without a caller.
    failed = actions.approve(conn, alice, actions.propose(conn, alice, "servicenow", "network", "Switch port dead", "x")["id"])
    assert failed["status"] == "failed" and len(sn.created) == 1
    erin = who("erin")
    actions.approve(conn, erin, actions.propose(conn, erin, "servicenow", "end user computing", "Dock broken", "x")["id"])
    assert "caller_id" not in sn.created[-1][1]
    with pytest.raises(actions.ActionError):
        actions.propose(conn, alice, "servicenow", "payroll", "t", "b")
    for a in actions.list_for(conn, alice) + actions.list_for(conn, erin):
        conn.execute("DELETE FROM actions WHERE id = ?", (a["id"],))
    conn.commit()
