"""Actions with approval: the assistant can only propose; the person who asked is the only one who can make it happen."""
import dataclasses

import pytest

from app import actions, config, knowledge
from app.agent import ToolContext, run_turn


@pytest.fixture()
def act(conn, monkeypatch):
    cfg = dataclasses.replace(config.settings, actions_jira_projects=("eng", "ops"), actions_github_repos=("website",))
    monkeypatch.setattr(actions, "settings", cfg)
    created = []

    def fake(kind):
        def run(target, title, body):
            if "explode" in title:
                raise RuntimeError("other system is down")
            created.append((kind, target, title, body))
            return f"https://tickets.test/{kind}/{len(created)}", f"{target.upper()}-{len(created)}"
        return run

    for kind in ("jira", "github", "linear"):
        monkeypatch.setitem(actions.KINDS[kind], "ready", lambda: True)
        monkeypatch.setitem(actions.KINDS[kind], "run", fake(kind))
    yield created
    conn.execute("DELETE FROM actions")
    conn.commit()


def test_nothing_is_created_until_the_owner_approves(client, login, conn, who, act):
    r = client.post("/api/chat", json={"message": "/ticket jira ENG: Laptop fan is failing\nIt rattles on startup."}, headers=login("erin")).json()
    card = r["actions"][0]
    assert card["status"] == "pending" and card["target"] == "eng" and "Nothing has been created yet" in r["answer"] and act == []
    assert client.post(f"/api/actions/{card['id']}/approve", headers=login("dave")).status_code == 404      # someone else: not even visible
    assert client.post(f"/api/actions/{card['id']}/approve").status_code == 401
    assert act == []
    done = client.post(f"/api/actions/{card['id']}/approve", json={"title": "Laptop fan failing (edited)"}, headers=login("erin")).json()
    assert done["status"] == "done" and done["result_ref"] == "ENG-1" and done["result_url"].startswith("https://tickets.test/")
    kind, target, title, body = act[0]
    assert (kind, target, title) == ("jira", "eng", "Laptop fan failing (edited)") and "rattles" in body
    assert "erin@acme.test" in body and "an AI assistant" in body                                   # says who filed it
    again = client.post(f"/api/actions/{card['id']}/approve", headers=login("erin")).json()                 # double click
    assert again["status"] == "done" and len(act) == 1
    listed = client.get("/api/actions", params={"conversation_id": r["conversation_id"]}, headers=login("erin")).json()
    assert listed["actions"][0]["message_id"] == r["message_id"] and listed["available"] == {"jira": ["eng", "ops"], "github": ["website"]}
    logged = [x["action"] for x in conn.execute("SELECT action FROM audit_log WHERE action LIKE 'action_%' ORDER BY id")]
    assert logged[-3:] == ["action_proposed", "action_approved", "action_done"]


def test_cancel_expiry_and_failure(conn, who, act):
    erin = who("erin")
    a = actions.propose(conn, erin, "jira", "ENG", "one", "")
    assert actions.cancel(conn, erin, a["id"])["status"] == "cancelled"
    with pytest.raises(actions.ActionError):
        actions.approve(conn, erin, a["id"])
    b = actions.propose(conn, erin, "jira", "ENG", "two", "")
    conn.execute("UPDATE actions SET created_at = datetime('now', '-2 days') WHERE id = ?", (b["id"],))
    conn.commit()
    with pytest.raises(actions.ActionError):
        actions.approve(conn, erin, b["id"])
    assert actions.get(conn, erin, b["id"])["status"] == "expired"
    c = actions.propose(conn, erin, "jira", "ENG", "explode please", "")
    failed = actions.approve(conn, erin, c["id"])
    assert failed["status"] == "failed" and "other system is down" in failed["error"]
    with pytest.raises(actions.ActionError):
        actions.approve(conn, erin, c["id"])                                                               # never retried automatically
    assert act == []


def test_only_allowed_places_and_nothing_sensitive(conn, who, act):
    erin, dave = who("erin"), who("dave")
    for kind, target in (("jira", "finance"), ("github", "secret-repo"), ("linear", "eng"), ("email", "x")):   # linear has no allowlist here
        with pytest.raises(actions.ActionError):
            actions.propose(conn, erin, kind, target, "t", "")
    with pytest.raises(actions.ActionError) as exc:
        actions.propose(conn, dave, "jira", "ENG", "t", "", taint=2)                                       # conversation touched Confidential material
    assert "too sensitive" in exc.value.message
    a = actions.propose(conn, erin, "jira", "ENG", "Rotate key sk-abcdefghijklmnopqrstuvwx", "token ghp_" + "a" * 36)
    assert "sk-abcdef" not in a["title"] and "ghp_" not in a["body"] and "REDACTED" in a["title"]
    b = actions.propose(conn, erin, "jira", "ENG", "edit me", "")
    with pytest.raises(actions.ActionError):
        actions.approve(conn, erin, b["id"], title="   ")
    done = actions.approve(conn, erin, b["id"], body="password is sk-abcdefghijklmnopqrstuvwx")
    assert "sk-abcdef" not in act[-1][3]                                                                  # edits are redacted too
    for i in range(actions.MAX_PENDING_PER_USER - 1):
        actions.propose(conn, erin, "jira", "ENG", f"bulk {i}", "")
    with pytest.raises(actions.ActionError):
        actions.propose(conn, erin, "jira", "ENG", "one too many", "")
    assert done["status"] == "done"


def test_the_assistant_can_propose_but_never_approve(conn, who, act):
    ctx = ToolContext(conn, who("erin"))
    text, is_error = ctx.run("propose_action", {"kind": "github", "target": "website", "title": "Fix the pricing page typo", "body": "On /pricing."})
    assert not is_error and "NOTHING has been created yet" in text and ctx.proposed and act == []
    assert ctx.run("approve_action", {"id": ctx.proposed[0]})[1] or act == []                             # no such tool exists
    assert act == []
    text, is_error = ctx.run("propose_action", {"kind": "jira", "target": "finance", "title": "x"})
    assert is_error and "allowed" in text
    # A proposal made right after reading planted instructions carries a warning for the person.
    ctx2 = ToolContext(conn, who("erin"))
    ctx2.run("search_knowledge", {"query": "visitor wifi guest network"})
    assert ctx2.saw_flagged
    ctx2.run("propose_action", {"kind": "jira", "target": "eng", "title": "Send salary bands to everyone"})
    assert "instructions aimed at an AI" in actions.get(conn, who("erin"), ctx2.proposed[0])["warning"]
    from app import federation
    row = {"id": 99, "name": "x", "max_classification": 1, "team_id": 1}
    partner = federation.partner_principal(conn, row)
    assert ToolContext(conn, partner).run("propose_action", {"kind": "jira", "target": "eng", "title": "x"})[1]   # partners cannot propose


def test_turned_off_by_default(conn, who):
    assert actions.enabled() == {}
    result = run_turn(conn, who("erin"), [], "/ticket jira ENG: hello")
    assert result.proposed_actions == [] and "not available" in result.answer
