"""Company Brain as an MCP server: a personal token, the same access rules, one more ceiling, read-only."""
import dataclasses
import time

import pytest

from app import chat, knowledge, main, mcp_server, memory
from tests.test_reporting import line  # noqa: F401  (Dave <- Bob <- Alice, Dave <- Carol <- Erin)
from tests.test_updates import kestrel  # noqa: F401  (Kestrel items from seven sources)


@pytest.fixture()
def mcp(client, conn, login, monkeypatch):
    on = dataclasses.replace(mcp_server.settings, mcp=True, mcp_max_classification=1, mcp_token_days=90)
    monkeypatch.setattr(mcp_server, "settings", on)
    monkeypatch.setattr(main, "settings", on)

    class Door:
        def token(self, who, name="laptop"):
            return client.post("/api/tokens", json={"name": name}, headers=login(who)).json()["token"]

        def post(self, token, method, params=None, **headers):
            auth = {"Authorization": f"Bearer {token}"} if token else {}
            return client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                               headers={"Accept": "application/json, text/event-stream", **auth, **headers})

        def call(self, token, tool, **args):
            r = self.post(token, "tools/call", {"name": tool, "arguments": args})
            assert r.status_code == 200, r.text
            result = r.json()["result"]
            return "\n".join(b["text"] for b in result["content"]), bool(result.get("isError"))

    yield Door()
    conn.execute("DELETE FROM access_tokens")
    conn.execute("DELETE FROM memories WHERE content LIKE 'mcp-%'")
    conn.commit()


def test_it_is_off_unless_the_company_switches_it_on(client, login):
    assert client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code == 404
    assert client.post("/api/tokens", json={"name": "x"}, headers=login("erin")).status_code == 404
    assert client.get("/api/tokens", headers=login("erin")).json()["enabled"] is False


def test_only_a_valid_personal_token_gets_in(mcp, client, conn, login, monkeypatch):
    token = mcp.token("erin")
    assert token.startswith("cb_mcp_") and mcp.post(token, "tools/list").status_code == 200
    web = login("erin")["Authorization"].removeprefix("Bearer ")
    for bad in ("", "cb_mcp_made-up", web, token + "x", token[:-1]):
        assert mcp.post(bad, "tools/list").status_code == 401, bad[:12]
    assert client.get("/api/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401      # works at this door only
    # Only a hash is kept, the list never shows the token, and a person sees and revokes only their own.
    assert token not in str([tuple(r) for r in conn.execute("SELECT * FROM access_tokens")])
    listed = client.get("/api/tokens", headers=login("erin")).json()
    assert token not in str(listed) and [t["name"] for t in listed["tokens"]] == ["laptop"] and listed["max_classification"] == "Internal"
    assert client.get("/api/tokens", headers=login("dave")).json()["tokens"] == []
    token_id = listed["tokens"][0]["id"]
    assert client.delete(f"/api/tokens/{token_id}", headers=login("dave")).status_code == 404 and mcp.post(token, "tools/list").status_code == 200
    assert client.delete(f"/api/tokens/{token_id}", headers=login("erin")).status_code == 200 and mcp.post(token, "tools/list").status_code == 401
    # Tokens expire, and there is a limit to how many a person can hold.
    token = mcp.token("erin")
    conn.execute("UPDATE access_tokens SET expires_at = ?", (time.time() - 1,))
    conn.commit()
    assert mcp.post(token, "tools/list").status_code == 401
    for i in range(mcp_server.MAX_TOKENS_PER_PERSON):
        mcp.token_made = mcp.token("erin", f"t{i}")
    assert client.post("/api/tokens", json={"name": "one too many"}, headers=login("erin")).status_code == 400
    # Switched off again, a token made earlier opens nothing.
    monkeypatch.setattr(mcp_server, "settings", dataclasses.replace(mcp_server.settings, mcp=False))
    assert mcp.post(mcp.token_made, "tools/list").status_code == 404
    monkeypatch.setattr(mcp_server, "settings", dataclasses.replace(mcp_server.settings, mcp=True))
    # A request that names another host is refused before anything else (a web page cannot aim a browser at it).
    assert mcp.post(mcp.token("dave"), "tools/list", Host="evil.example").status_code in (400, 403, 421)


def test_the_tools_are_read_only_and_answer_as_that_person(mcp, conn, who):
    tools = {t["name"]: t for t in mcp.post(mcp.token("alice"), "tools/list").json()["result"]["tools"]}
    assert sorted(tools) == ["latest_updates", "my_work", "read_document", "recall_memory", "search_knowledge", "team_update"]
    assert all(t["annotations"]["readOnlyHint"] is True and t["annotations"]["destructiveHint"] is False for t in tools.values())
    alice, erin, bob, dave = (mcp.token(w) for w in ("alice", "erin", "bob", "dave"))
    found, _ = mcp.call(alice, "search_knowledge", query="on-call runbook")
    assert "Engineering On-Call Runbook" in found and 'classification="Internal"' in found
    assert "On-Call Runbook" not in mcp.call(erin, "search_knowledge", query="on-call runbook")[0]             # not her team's
    doc_id = int(found.split('<document id="')[1].split('"')[0])
    assert "On-Call Runbook" in mcp.call(alice, "read_document", doc_id=doc_id)[0]
    assert mcp.call(erin, "read_document", doc_id=doc_id)[0] == mcp.call(erin, "read_document", doc_id=987654)[0] == "Document not found."
    # The ceiling for this door: Bob may read Confidential documents in the app, and Dave Restricted ones. Not here.
    assert "Salary Bands 2026" not in mcp.call(bob, "search_knowledge", query="salary bands by level")[0]
    assert "acqui" not in mcp.call(dave, "search_knowledge", query="are we acquiring another company")[0].lower()
    salary = conn.execute("SELECT id FROM documents WHERE title LIKE 'Salary Bands%'").fetchone()["id"]
    assert mcp.call(bob, "read_document", doc_id=salary)[0] == "Document not found."
    # Text aimed at an AI is handed over labelled, and secrets are redacted on the way out.
    assert "<warning>" in mcp.call(erin, "search_knowledge", query="visitor wifi guest network")[0]
    leaky = knowledge.add_document(conn, title="Zorblat deploy notes", body="Zorblat deploys use the key sk-abcdefghijklmnopqrstuvwx1234 from the vault.",
                                   classification=0, owner_id=None, acl=[("everyone", "")])
    try:
        for text in (mcp.call(erin, "search_knowledge", query="Zorblat deploy")[0], mcp.call(erin, "read_document", doc_id=leaky)[0]):
            assert "Zorblat deploys use the key" in text and "sk-abcdef" not in text
    finally:
        knowledge.delete_document(conn, leaky)
    # Memories: her own Internal one, not one saved from a Confidential conversation, and not somebody else's.
    memory.remember(conn, who("erin"), "mcp-note the wombat key is in the vault", classification=1)
    conn.execute("UPDATE memories SET content = content || ' as sk-abcdefghijklmnopqrstuvwx1234' WHERE content LIKE 'mcp-note%'")  # saved before redaction existed
    conn.commit()
    memory.remember(conn, who("erin"), "mcp-secret the wombat margin is 41 percent", classification=2)
    memory.remember(conn, who("dave"), "mcp-dave the wombat deal closes Friday", classification=0)
    recalled, _ = mcp.call(erin, "recall_memory", query="wombat")
    assert "mcp-note" in recalled and "sk-abcdef" not in recalled and "margin" not in recalled and "mcp-dave" not in recalled
    # Each call is in the audit log under the person's own name.
    row = conn.execute("SELECT user_id, detail FROM audit_log WHERE action = 'mcp_tool_called' ORDER BY id DESC LIMIT 1").fetchone()
    assert row["user_id"] == who("erin").id and "recall_memory" in row["detail"]


def test_who_the_person_is_today_decides_not_who_they_were_when_the_token_was_made(mcp, conn, who, monkeypatch):
    alice = mcp.token("alice")
    team = conn.execute("SELECT team_id FROM user_teams WHERE user_id = ?", (who("alice").id,)).fetchall()
    try:
        conn.execute("DELETE FROM user_teams WHERE user_id = ?", (who("alice").id,))       # moved off the engineering team
        conn.commit()
        assert "On-Call Runbook" not in mcp.call(alice, "search_knowledge", query="on-call runbook")[0]
        conn.execute("UPDATE users SET active = 0 WHERE id = ?", (who("alice").id,))       # and then left the company
        conn.commit()
        assert mcp.post(alice, "tools/list").status_code == 401
    finally:
        conn.execute("UPDATE users SET active = 1 WHERE email = 'alice@acme.test'")
        conn.executemany("INSERT OR IGNORE INTO user_teams (user_id, team_id) SELECT id, ? FROM users WHERE email = 'alice@acme.test'", [(t["team_id"],) for t in team])
        conn.commit()
    # The person's rate limit covers this door too.
    monkeypatch.setattr(chat, "settings", dataclasses.replace(chat.settings, rate_limit_per_minute=0))
    text, is_error = mcp.call(alice, "search_knowledge", query="on-call runbook")
    assert is_error and "Too many" in text


def test_updates_through_this_door_follow_the_same_lines_as_the_chat(mcp, conn, who, kestrel):
    alice, erin, bob, carol, admin = (mcp.token(w) for w in ("alice", "erin", "bob", "carol", "admin"))
    # The latest on a topic: newest first, and only what each person may read.
    hers, _ = mcp.call(alice, "latest_updates", topic="project Kestrel")
    assert hers.index("Kestrel payment retries") < hers.index("Slack #kestrel") < hers.index("KES-1") < hers.index("vendor quote")
    assert 'status="In Progress"' in hers and "<document id=" in hers
    theirs, _ = mcp.call(erin, "latest_updates", topic="Kestrel")
    assert "KES-1" in theirs and "vendor quote" in theirs and "payment retries" not in theirs and "launch moved" not in theirs and "budget" not in theirs
    assert "most recent before that" in mcp.call(erin, "latest_updates", topic="Kestrel", days=1)[0]
    assert mcp.call(erin, "latest_updates", topic="zzyzx nothing")[0].startswith(("None of these is a strong match", "Nothing about that"))
    # Her own work, for anyone.
    mine, _ = mcp.call(alice, "my_work")
    assert "What you have been working on" in mine and "KES-1" in mine
    # A team's work, for its own line of managers only.
    team, failed = mcp.call(bob, "team_update")
    assert not failed and "Alice" in team and "KES-1" in team and "Erin" not in team
    one, failed = mcp.call(bob, "team_update", person="alice")
    assert not failed and "KES-1" in one
    refused = [mcp.call(bob, "team_update", person=name) for name in ("erin", "nobody at all")]            # another branch, and nobody real
    assert all(failed for _, failed in refused) and refused[0][0] == refused[1][0] and "KES-1" not in refused[0][0]
    assert "KES-1" not in mcp.call(carol, "team_update")[0] and "Alice" not in mcp.call(carol, "team_update")[0]
    assert "Nobody reports to you" in mcp.call(admin, "team_update")[0]                                 # an admin is not a manager
    assert "Nobody reports to you" in mcp.call(alice, "team_update")[0]
    seen = conn.execute("SELECT user_id, detail FROM audit_log WHERE action = 'team_update_viewed' ORDER BY id DESC LIMIT 1").fetchone()
    assert '"mcp"' in seen["detail"]


def test_the_ceiling_for_this_door_covers_updates_too(mcp, conn, who, line):
    from app.connectors.base import SyncStats, apply_sync
    from tests.test_reporting import ALICE, ticket
    apply_sync(conn, "upd-ceiling", [ticket("HR-7", "gecko pay review", [ALICE], classification=2, acl=[("everyone", "")])], SyncStats())
    try:
        bob, alice = mcp.token("bob"), mcp.token("alice")
        assert reporting_titles(conn, who("bob")) == ["HR-7: gecko pay review"]                          # Bob's clearance covers it in the app
        for text in (mcp.call(bob, "team_update")[0], mcp.call(bob, "latest_updates", topic="gecko pay review")[0], mcp.call(alice, "my_work")[0]):
            assert "gecko" not in text
    finally:
        for row in conn.execute("SELECT id FROM documents WHERE connector = 'upd-ceiling'").fetchall():
            knowledge.delete_document(conn, row["id"])
        conn.commit()


def reporting_titles(conn, p):
    from app import reporting
    return [i["title"] for person in reporting.team_update(conn, p)["people"] for i in reporting.everything(person) if "gecko" in i["title"]]
