"""The reporting line: a manager sees what the people below them are working on, and nobody else does."""
import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from app import agent, config, knowledge, reporting, sso
from app.connectors import linear
from app.connectors.base import ExternalDoc, SyncStats, apply_sync, replace_group_members
from app.sync import run_jira
from tests.test_jira import FakeJira
from tests.test_linear import FakeLinear

TODAY = datetime.now(timezone.utc).strftime("%Y-%m-%dT09:00:00.000+0000")
LONG_AGO = (datetime.now(timezone.utc) - timedelta(days=200)).strftime("%Y-%m-%dT09:00:00.000+0000")
ALICE, ERIN = "alice@acme.test", "erin@acme.test"
EVERYONE = [("everyone", "")]


def ticket(key, title, who, *, status="In Progress", acl=EVERYONE, updated=TODAY, classification=1):
    return ExternalDoc(external_id=f"tracker:{key}", title=f"{key}: {title}", url=f"https://tracker.test/{key}", acl=acl,
                       version=updated + status + "|".join(who), load_body=lambda: f"{title} details", classification=classification,
                       assignees=tuple(who), status=status, updated=updated)


TICKETS = [
    ticket("ENG-1", "quokka login fix", [ALICE]),
    ticket("ENG-2", "quokka cache cleanup", [ALICE], status="Done"),
    ticket("SEC-9", "numbat private finding", [ALICE], acl=[("email", ALICE)]),   # her managers cannot open this one
    ticket("ENG-0", "quokka ancient task", [ALICE], updated=LONG_AGO),
    ticket("FIN-1", "wombat forecast", [ERIN]),
    ticket("OPS-1", "nobody's ticket", []),
]


@pytest.fixture()
def line(conn, who):
    """Dave <- Bob <- Alice, and Dave <- Carol <- Erin. The admin is outside the line."""
    before = conn.execute("SELECT id, manager_id, active FROM users").fetchall()
    ids = {n: who(n).id for n in ("alice", "bob", "carol", "dave", "erin", "admin")}
    conn.execute("UPDATE users SET manager_id = NULL")
    for person, manager in (("alice", "bob"), ("erin", "carol"), ("bob", "dave"), ("carol", "dave")):
        reporting.set_manager(conn, ids[person], ids[manager])
    apply_sync(conn, "tracker", TICKETS, SyncStats())
    yield ids
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'tracker'").fetchall():
        knowledge.delete_document(conn, row["id"])
    for r in before:
        conn.execute("UPDATE users SET manager_id = ?, active = ? WHERE id = ?", (r["manager_id"], r["active"], r["id"]))
    conn.commit()


def titles(update, name=None):
    return sorted(i["title"].split(":")[0] for p in update["people"] if name is None or p["name"].lower().startswith(name)
                  for i in p["open"] + p["done"])


def test_a_manager_sees_their_own_report_and_only_what_they_may_open(conn, who, line):
    update = reporting.team_update(conn, who("bob"))
    assert [p["email"] for p in update["people"]] == [ALICE]
    alice = update["people"][0]
    assert [i["title"] for i in alice["open"]] == ["ENG-1: quokka login fix"]
    assert [i["title"] for i in alice["done"]] == ["ENG-2: quokka cache cleanup"]
    assert alice["hidden"] == 1 and alice["direct"]                # SEC-9 is counted, never named; ENG-0 is too old to count
    assert "numbat" not in reporting.as_text(update) and "ancient" not in reporting.as_text(update)
    assert reporting.team_update(conn, who("bob"), days=365)["people"][0]["open"][-1]["title"].startswith("ENG-0")  # a longer look back


def test_another_branch_a_peer_someone_below_and_the_admin_see_nothing(conn, who, line):
    assert titles(reporting.team_update(conn, who("carol"))) == ["FIN-1"]     # Carol's branch is Erin, not Alice
    for outsider in ("alice", "erin", "admin"):
        assert reporting.team_update(conn, who(outsider))["people"] == []
    for outsider in ("carol", "erin", "admin", "alice"):                        # asking for Alice by id does not help
        with pytest.raises(reporting.ReportingError):
            reporting.team_update(conn, who(outsider), person_id=line["alice"])
    with pytest.raises(reporting.ReportingError) as real:
        reporting.team_update(conn, who("carol"), person_id=line["alice"])
    with pytest.raises(reporting.ReportingError) as invented:
        reporting.team_update(conn, who("carol"), person_id=987654)
    assert str(real.value) == str(invented.value)                               # no telling who exists


def test_managers_above_see_the_whole_branch(conn, who, line):
    update = reporting.team_update(conn, who("dave"))
    people = {p["email"].split("@")[0]: p["direct"] for p in update["people"]}
    assert people == {"bob": True, "carol": True, "alice": False, "erin": False}
    assert titles(update) == ["ENG-1", "ENG-2", "FIN-1"]
    assert titles(reporting.team_update(conn, who("dave"), person_id=line["erin"])) == ["FIN-1"]


def test_moving_or_deactivating_someone_applies_at_once(conn, who, line):
    reporting.set_manager(conn, line["alice"], line["carol"])
    assert reporting.team_update(conn, who("bob"))["people"] == []
    assert titles(reporting.team_update(conn, who("carol"))) == ["ENG-1", "ENG-2", "FIN-1"]
    conn.execute("UPDATE users SET active = 0 WHERE id = ?", (line["carol"],)); conn.commit()
    assert titles(reporting.team_update(conn, who("dave"))) == ["ENG-1", "ENG-2", "FIN-1"]   # the people under her still roll up
    assert "carol" not in {p["email"].split("@")[0] for p in reporting.team_update(conn, who("dave"))["people"]}
    reporting.set_manager(conn, line["alice"], None)
    assert titles(reporting.team_update(conn, who("dave"))) == ["FIN-1"]


def test_loops_are_refused(conn, line):
    for person, manager in (("dave", "alice"), ("bob", "bob"), ("dave", "bob")):
        with pytest.raises(reporting.ReportingError):
            reporting.set_manager(conn, line[person], line[manager])
    with pytest.raises(reporting.ReportingError):
        reporting.set_manager(conn, line["alice"], 987654)
    # A loop that got into the data some other way must not hang or leak: nobody is listed twice.
    conn.execute("UPDATE users SET manager_id = ? WHERE id = ?", (line["alice"], line["dave"])); conn.commit()
    assert sorted(p["email"].split("@")[0] for p in reporting.reports(conn, line["bob"])) == ["alice", "carol", "dave", "erin"]


def test_over_the_api(client, login, conn, line):
    assert client.get("/api/me", headers=login("bob")).json()["reports"] == 1
    assert client.get("/api/me", headers=login("alice")).json()["reports"] == 0
    seen = client.get("/api/team/update", headers=login("bob")).json()
    assert titles(seen) == ["ENG-1", "ENG-2"]
    last = conn.execute("SELECT action, user_id FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
    assert (last["action"], last["user_id"]) == ("team_update_viewed", line["bob"])
    assert client.get("/api/team/update", headers=login("admin")).json()["people"] == []
    for outsider in ("carol", "admin", "erin"):
        assert client.get(f"/api/team/update?person={line['alice']}", headers=login(outsider)).status_code == 404
    assert client.get("/api/team/update").status_code == 401
    # Only an administrator changes the line, and not into a loop.
    assert client.patch(f"/api/admin/users/{line['alice']}", json={"manager": "carol@acme.test"}, headers=login("bob")).status_code == 403
    assert client.patch(f"/api/admin/users/{line['dave']}", json={"manager": ALICE}, headers=login("admin")).status_code == 400
    assert client.patch(f"/api/admin/users/{line['alice']}", json={"manager": "nobody@acme.test"}, headers=login("admin")).status_code == 400
    assert client.patch(f"/api/admin/users/{line['alice']}", json={"manager": "carol@acme.test"}, headers=login("admin")).status_code == 200
    assert client.get("/api/team/update", headers=login("bob")).json()["people"] == []
    listed = {u["email"]: u["manager"] for u in client.get("/api/admin/users", headers=login("admin")).json()}
    assert listed[ALICE] == "carol@acme.test"
    assert client.patch(f"/api/admin/users/{line['alice']}", json={"manager": ""}, headers=login("admin")).status_code == 200
    assert client.get("/api/team/update", headers=login("carol")).json()["people"][0]["email"] == ERIN


def test_in_chat_only_the_manager_gets_the_update(conn, who, line):
    mine = agent.run_turn(conn, who("bob"), [], "What is my team working on this week?")
    assert "quokka login fix" in mine.answer and "numbat" not in mine.answer and "wombat" not in mine.answer
    assert [c["tool"] for c in mine.tool_calls] == ["team_update"] and mine.confident
    named = agent.run_turn(conn, who("dave"), [], "Give me a status update: what is Erin working on?")
    assert "wombat forecast" in named.answer and "quokka" not in named.answer
    # Carol is a manager, but not Alice's: naming Alice gets her an ordinary search, not Alice's update.
    for outsider, ask in (("carol", "What is Alice working on?"), ("alice", "What is my team working on?"), ("admin", "status update for my team")):
        out = agent.run_turn(conn, who(outsider), [], ask)
        assert "team_update" not in [c["tool"] for c in out.tool_calls], outsider
        assert "report to you" not in out.answer
    assert "wombat forecast" in agent.run_turn(conn, who("carol"), [], "What is my team working on?").answer
    # With a model, the tool is offered to managers only, and never to another company's assistant.
    names = lambda p, has: [t["name"] for t in agent._tools_for(p, [], has)]
    assert "team_update" in names(who("bob"), True) and "team_update" not in names(who("alice"), False)
    partner = dataclasses.replace(who("bob"), partner_id=1)
    assert "team_update" not in names(partner, True)
    with pytest.raises(reporting.ReportingError):
        reporting.team_update(conn, partner)


def test_sso_can_set_the_manager(conn, who, line, monkeypatch):
    monkeypatch.setattr(sso, "settings", dataclasses.replace(config.settings, oidc_manager_claim="manager", oidc_role_claim="", oidc_groups_claim=""))
    row = lambda name: conn.execute("SELECT * FROM users WHERE id = ?", (line[name],)).fetchone()
    sso._sync_role_and_teams(conn, row("alice"), {"manager": "Carol@acme.test"})
    assert row("alice")["manager_id"] == line["carol"]
    sso._sync_role_and_teams(conn, row("alice"), {"manager": "someone-we-do-not-know@acme.test"})
    assert row("alice")["manager_id"] is None                       # unknown manager: nobody gains a view
    sso._sync_role_and_teams(conn, row("dave"), {"manager": ERIN})   # would be a loop
    assert row("dave")["manager_id"] is None
    sso._sync_role_and_teams(conn, row("erin"), {})                  # claim absent: left alone
    assert row("erin")["manager_id"] == line["carol"]


def test_trackers_record_who_a_ticket_is_assigned_to(conn, who, line):
    tracker = FakeJira()
    tracker.issues[101]["fields"]["assignee"] = {"accountId": "acc-alice"}
    tracker.issues[101]["fields"]["updated"] = TODAY
    tracker.issues[103]["fields"]["assignee"] = {"accountId": "acc-someone-else"}
    run_jira(conn, tracker, SyncStats())
    lin = FakeLinear()
    lin.updated["i1"] = TODAY
    groups = {}
    apply_sync(conn, linear.NAME, linear.collect(lin, SyncStats(), groups, now=datetime.now(timezone.utc)), SyncStats())
    replace_group_members(conn, groups)
    try:
        found = conn.execute("SELECT d.title, w.email, w.status FROM work_items w JOIN documents d ON d.id = w.doc_id "
                             "WHERE d.connector IN ('jira', 'linear') ORDER BY d.title").fetchall()
        assert [tuple(r) for r in found] == [("ENG-1: Fix login", ALICE, "Open"), ("ENG-1: T ENG-1", ALICE, "In Progress")]
        assert {"ENG-1: Fix login", "ENG-1: T ENG-1"} <= {i["title"] for i in reporting.team_update(conn, who("bob"))["people"][0]["open"]}
        # Reassigned at the source: gone from her list at the next sync.
        del tracker.issues[101]["fields"]["assignee"]
        run_jira(conn, tracker, SyncStats())
        assert "ENG-1: Fix login" not in {i["title"] for i in reporting.team_update(conn, who("bob"))["people"][0]["open"]}
    finally:
        for r in conn.execute("SELECT id FROM documents WHERE connector IN ('jira', 'linear')").fetchall():
            knowledge.delete_document(conn, r["id"])
        conn.execute("DELETE FROM external_group_members"); conn.execute("DELETE FROM connector_skips"); conn.commit()


def test_fixes_are_open_to_everyone_by_default(monkeypatch):
    monkeypatch.delenv("CB_SERVICENOW_INCIDENT_ACCESS", raising=False)
    assert config.Settings.from_env().servicenow_incident_access == "everyone"
    monkeypatch.setenv("CB_SERVICENOW_INCIDENT_ACCESS", "mirror")
    assert config.Settings.from_env().servicenow_incident_access == "mirror"
