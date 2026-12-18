"""Forgetting what is no longer needed: unused memories, and what a relay knows about who asked whom."""
import dataclasses
import time

import pytest

from app import community, housekeeping, memory


@pytest.fixture()
def clean(conn):
    yield
    for table in ("community_relayed", "community_clusters", "community_fix_record"):
        conn.execute(f"DELETE FROM {table}")
    conn.execute("DELETE FROM memories WHERE content LIKE 'hk-%'")
    conn.commit()


def test_memories_nobody_uses_are_forgotten_and_used_ones_are_kept(conn, who, clean, monkeypatch):
    erin = who("erin")
    ids = {name: memory.remember(conn, erin, f"hk-{name} the wombat supplier is Orbital") for name in ("stale", "recalled", "listed", "fresh")}
    for name in ("stale", "recalled", "listed"):
        conn.execute("UPDATE memories SET created_at = datetime('now', '-400 days'), last_used_at = datetime('now', '-400 days') WHERE id = ?", (ids[name],))
    conn.execute("UPDATE memories SET content = 'hk-recalled the zebra budget is 40' WHERE id = ?", (ids["recalled"],))
    conn.commit()
    assert [m["id"] for m in memory.recall(conn, erin, "zebra budget", used=True)] == [ids["recalled"]]     # the assistant recalls one
    memory.recall(conn, erin, limit=200)                                # someone opening the Memory screen is not use
    memory.recall(conn, erin, "nothing-matches-this", used=True)        # nor is a search that found nothing and fell back to recent ones
    monkeypatch.setattr(housekeeping, "settings", dataclasses.replace(housekeeping.settings, memory_keep_days=365))
    assert housekeeping.run(conn)["memories"] == 2
    left = {m["id"] for m in memory.recall(conn, erin, limit=200)}
    assert ids["recalled"] in left and ids["fresh"] in left and ids["stale"] not in left and ids["listed"] not in left
    monkeypatch.setattr(housekeeping, "settings", dataclasses.replace(housekeeping.settings, memory_keep_days=0))
    conn.execute("UPDATE memories SET last_used_at = datetime('now', '-4000 days') WHERE id = ?", (ids["fresh"],))
    conn.commit()
    assert housekeeping.run(conn)["memories"] == 0                      # 0 = keep until someone deletes it


def test_the_relay_forgets_who_asked_but_keeps_how_the_fix_did(conn, clean, monkeypatch):
    monkeypatch.setattr(community, "settings", dataclasses.replace(community.settings, exchange_alert_hours=24, exchange_keep_days=30))
    now, day = time.time(), 86400

    def cluster(age_days):
        return conn.execute("INSERT INTO community_clusters (context, question, fix, first_at, last_at) VALUES ('{}', 'VPN stuck', 'do this', ?, ?)",
                            (now - age_days * day, now - age_days * day)).lastrowid

    def exchange(ref, asker, outcome, age_days, cluster_id=None, fix="fix-a", answerer=9):
        conn.execute("INSERT INTO community_relayed (ref, asker_id, answerer_id, fix_id, cluster_id, outcome, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (ref, asker, answerer, fix, cluster_id, outcome, now - age_days * day))

    old_problem, open_problem = cluster(2), cluster(0.5)
    exchange("r1", 1, "worked", 40)
    exchange("r2", 2, "failed", 45)
    exchange("r3", 2, "worked", 35)                    # member 2 changed its mind: only its latest report counts
    exchange("r4", 3, "failed", 50)
    exchange("r5", 3, "worked", 5)                     # member 3 reported again recently: the old report is superseded, not added
    exchange("r6", 4, "", 60)                          # never reported
    exchange("r7", 5, "worked", 2, cluster_id=old_problem)
    exchange("r8", 6, "worked", 1, cluster_id=open_problem)
    exchange("r9", 1, "failed", 40, fix="fix-b")
    conn.commit()
    before = community.track(conn, 9, "fix-a")
    assert before == {"worked": 5, "failed": 0}
    assert community.cleanup(conn, now) == {"problems": 1, "exchanges": 6}
    # The record is unchanged, but nothing older than 30 days says who asked, who answered or who reported.
    assert community.track(conn, 9, "fix-a") == before and community.track(conn, 9, "fix-b") == {"worked": 0, "failed": 1}
    assert [r["ref"] for r in conn.execute("SELECT ref FROM community_relayed ORDER BY ref")] == ["r5", "r7", "r8"]
    assert [tuple(r) for r in conn.execute("SELECT fix_id, worked, failed FROM community_fix_record ORDER BY fix_id")] == [("fix-a", 2, 0), ("fix-b", 0, 1)]
    # The problem's text and fix go once the alert window has passed; one still inside it stays.
    assert [r["id"] for r in conn.execute("SELECT id FROM community_clusters")] == [open_problem]
    assert conn.execute("SELECT cluster_id FROM community_relayed WHERE ref = 'r7'").fetchone()["cluster_id"] is None
    assert community.cleanup(conn, now) == {"problems": 0, "exchanges": 0}                # nothing is counted twice
    assert community.track(conn, 9, "fix-a") == before
    assert community._maybe_warn(conn, None) == 0
