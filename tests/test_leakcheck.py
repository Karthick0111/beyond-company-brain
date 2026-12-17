"""The leak test finds nothing on a healthy system, and does find a deliberately broken one."""
from app import access, knowledge, leakcheck


def test_no_leaks_and_no_misses(conn):
    report = leakcheck.run(conn, agent=True)   # the model is off in tests, so the assistant path is search-only
    assert report["ok"], leakcheck.summary(report)
    assert report["users"] >= 6 and report["documents"] >= 5 and report["checks"] > 200


def test_a_broken_permission_filter_is_caught(conn, monkeypatch):
    monkeypatch.setattr(knowledge, "can_read_clause", lambda p, alias="d": ("1", []))   # everyone can read everything
    report = leakcheck.run(conn)
    assert not report["ok"]
    assert {l["path"] for l in report["leaks"]} == {"document list", "open by id", "search"}


def test_an_overstrict_filter_is_reported_as_misses(conn, monkeypatch):
    monkeypatch.setattr(knowledge, "can_read_clause", lambda p, alias="d": ("0", []))
    report = leakcheck.run(conn)
    assert report["misses"] and not report["leaks"]


def test_stale_connector_content_matches(conn, who):
    doc = knowledge.add_document(conn, title="Stale wiki page", body="narwhal-stale content here", classification=1, owner_id=None,
                                 acl=[("everyone", "")], connector="gdrive", external_id="gdrive:stale-1")
    try:
        conn.execute("UPDATE documents SET synced_at = datetime('now', '-5 days') WHERE id = ?", (doc,))
        conn.commit()
        assert leakcheck.run(conn)["ok"]
    finally:
        knowledge.delete_document(conn, doc)


def test_admin_access_check(client, login, conn):
    rows = {r["title"]: r["id"] for r in conn.execute("SELECT id, title FROM documents")}
    secret = next(i for t, i in rows.items() if "cquisition" in t)
    r = client.get("/api/admin/explain", params={"email": "erin@acme.test", "doc": str(secret)}, headers=login("admin"))
    assert r.status_code == 200 and r.json()["allowed"] is False and r.json()["title"] is None   # admin can't read it either
    assert any("Clearance" in x or "Not shared" in x for x in r.json()["reasons"])
    r = client.get("/api/admin/explain", params={"email": "dave@acme.test", "doc": str(secret)}, headers=login("admin"))
    assert r.json()["allowed"] is True
    assert client.get("/api/admin/explain", params={"email": "erin@acme.test", "doc": str(secret)}, headers=login("erin")).status_code == 403
    assert client.get("/api/admin/explain", params={"email": "nobody@acme.test", "doc": "1"}, headers=login("admin")).status_code == 404
    r = client.post("/api/admin/leakcheck", headers=login("admin"))
    assert r.status_code == 200 and r.json()["ok"] and "0 leak(s)" in r.json()["summary"]


def test_admin_activity_summary(client, login):
    client.post("/api/chat", json={"message": "zzqx-nonexistent-topic"}, headers=login("erin"))
    client.post("/api/chat", json={"message": "paid time off policy"}, headers=login("erin"))
    s = client.get("/api/admin/stats", headers=login("admin")).json()
    assert s["questions"] >= 2 and s["found_nothing"] >= 1 and "zzqx-nonexistent-topic" in s["recent_unanswered"]
    assert s["answer_seconds_p50"] is not None and s["documents"] >= 5
    assert client.get("/api/admin/stats", headers=login("erin")).status_code == 403
