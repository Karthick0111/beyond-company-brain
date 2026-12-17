"""Semantic search must obey exactly the same access rules as keyword search."""
import re

import numpy as np
import pytest

from app import embeddings, knowledge
from tests.test_access import USERS, doc_id

CONCEPTS = {
    "pto": ["vacation", "time off", "pto", "annual leave"],
    "pay": ["salary", "compensation", "wages", "earn", "paid to"],
    "deal": ["acquire", "acquisition", "buying another", "takeover", "merger"],
    "outage": ["outage", "goes down", "incident", "failover"],
    "money": ["revenue", "runway", "cash", "bank"],
}


class FakeEmbedder:
    """Deterministic stand-in: texts about the same concept get the same direction."""

    def __init__(self, name="fake-v1"):
        self.name, self.calls, self.broken = name, 0, False

    def _vec(self, text):
        t = text.lower()
        return np.array([float(any(w in t for w in words)) for words in CONCEPTS.values()], dtype=np.float32)

    def embed_passages(self, texts):
        if self.broken:
            raise RuntimeError("model unavailable")
        self.calls += len(texts)
        return embeddings._unit(np.array([self._vec(t) for t in texts]))

    def embed_query(self, text):
        if self.broken:
            raise RuntimeError("model unavailable")
        return embeddings._unit(self._vec(text))


@pytest.fixture()
def fake(conn):
    emb = FakeEmbedder()
    embeddings.use(emb)
    knowledge.backfill(conn)
    yield emb
    embeddings.use(None)
    conn.execute("DELETE FROM chunk_vectors")
    knowledge._bump_vectors(conn)
    conn.commit()


def titles(conn, who, user, query):
    return [h["title"] for h in knowledge.search(conn, who(user), query)]


def test_finds_by_meaning_when_no_keyword_matches(conn, who, fake):
    q = "vacation allowance"  # shares no words with the PTO policy
    assert knowledge._keyword(conn, who("erin"), q, 10) == []
    assert titles(conn, who, "erin", q) == ["Paid Time Off Policy"]


def test_keyword_only_without_embedder(conn, who):
    assert titles(conn, who, "erin", "vacation allowance") == []


def test_best_semantic_match_is_withheld_from_people_who_cannot_read_it(conn, who, fake):
    q = "what do people earn here"
    assert "Salary Bands 2026" in titles(conn, who, "bob", q)
    for user in ["erin", "alice", "carol", "admin"]:
        assert "Salary Bands 2026" not in titles(conn, who, user, q)
    q = "takeover rumours"
    assert titles(conn, who, "dave", q)[0] == "Project Falcon: Acquisition Discussions"
    for user in ["erin", "alice", "bob", "carol", "admin"]:
        assert titles(conn, who, user, q) == []


@pytest.mark.parametrize("query", ["compensation", "takeover merger", "incident failover", "cash runway", "time off"])
def test_every_result_is_a_document_the_user_can_read(conn, who, fake, query):
    for user in USERS:
        p = who(user)
        allowed = {d["id"] for d in knowledge.list_documents(conn, p)}
        assert {h["doc_id"] for h in knowledge.search(conn, p, query, k=50)} <= allowed, user


def test_agent_tool_uses_semantic_search_safely(conn, who, fake):
    from app import agent
    text, _ = agent.ToolContext(conn, who("erin")).run("search_knowledge", {"query": "what do people earn here"})
    assert "155,000" not in text
    text, _ = agent.ToolContext(conn, who("bob")).run("search_knowledge", {"query": "what do people earn here"})
    assert "155,000" in text


def test_permission_changes_apply_immediately_despite_vector_cache(client, conn, who, login, fake):
    q = "what happens in an incident"
    assert "Engineering On-Call Runbook" in titles(conn, who, "alice", q)  # warms the cache
    alice = who("alice")
    client.patch(f"/api/admin/users/{alice.id}", json={"teams": []}, headers=login("admin"))
    try:
        assert "Engineering On-Call Runbook" not in titles(conn, who, "alice", q)
    finally:
        client.patch(f"/api/admin/users/{alice.id}", json={"teams": ["engineering"]}, headers=login("admin"))


def test_stale_connector_content_is_hidden_from_semantic_search(conn, who, fake):
    did = knowledge.add_document(conn, title="Synced note", body="Merger timeline details", classification=1,
                                 owner_id=None, acl=[("everyone", "")], connector="gdrive", external_id="gdrive:sem1")
    try:
        assert "Synced note" in titles(conn, who, "erin", "takeover")
        conn.execute("UPDATE documents SET synced_at = datetime('now', '-3 days') WHERE id = ?", (did,))
        conn.commit()
        assert "Synced note" not in titles(conn, who, "erin", "takeover")
    finally:
        knowledge.delete_document(conn, did)


def test_index_follows_document_changes(conn, who, fake):
    did = knowledge.add_document(conn, title="Team note", body="Nothing relevant yet", classification=1,
                                 owner_id=None, acl=[("everyone", "")], connector="gdrive", external_id="gdrive:sem2")
    try:
        assert "Team note" not in titles(conn, who, "erin", "takeover")
        knowledge.refresh_external(conn, did, acl=[("everyone", "")], classification=1, url="",
                                   title="Team note", body="We discussed the merger", external_version="2")
        assert "Team note" in titles(conn, who, "erin", "takeover")
    finally:
        knowledge.delete_document(conn, did)
    assert "Team note" not in titles(conn, who, "erin", "takeover")
    assert conn.execute("SELECT COUNT(*) AS n FROM chunk_vectors WHERE doc_id = ?", (did,)).fetchone()["n"] == 0


def test_backfill_and_model_change(conn, fake):
    status = knowledge.index_status(conn)
    assert status["mode"] == "semantic + keyword" and status["embedded"] == status["chunks"] > 0
    assert knowledge.backfill(conn) == 0  # nothing left to do
    newer = FakeEmbedder("fake-v2")
    embeddings.use(newer)
    assert knowledge.backfill(conn) == status["chunks"]  # every passage re-embedded for the new model
    assert conn.execute("SELECT COUNT(DISTINCT model) AS n FROM chunk_vectors").fetchone()["n"] == 1


def test_embedding_failure_falls_back_to_keyword(conn, who, fake):
    fake.broken = True
    assert titles(conn, who, "erin", "PTO carry over")[0] == "Paid Time Off Policy"  # keyword still works
    did = knowledge.add_document(conn, title="Added during outage of the model", body="quokka-fallback text",
                                 classification=1, owner_id=None, acl=[("everyone", "")])
    try:
        assert titles(conn, who, "erin", "quokka-fallback") == ["Added during outage of the model"]
        fake.broken = False
        assert knowledge.backfill(conn) == 1  # picked up once the model is back
    finally:
        knowledge.delete_document(conn, did)


def test_real_model_understands_paraphrases(conn, who):
    """Uses the actual local model when it is available (skipped offline)."""
    try:
        real = embeddings.LocalEmbedder("BAAI/bge-small-en-v1.5")
    except Exception as exc:
        pytest.skip(f"embedding model not available: {exc}")
    embeddings.use(real)
    try:
        knowledge.backfill(conn)
        assert titles(conn, who, "erin", "how much vacation do I get")[0] == "Paid Time Off Policy"
        assert titles(conn, who, "dave", "are we buying another company")[0] == "Project Falcon: Acquisition Discussions"
        assert "Project Falcon: Acquisition Discussions" not in titles(conn, who, "erin", "are we buying another company")
        assert "Salary Bands 2026" in titles(conn, who, "bob", "what do we pay staff engineers")
        assert "Salary Bands 2026" not in titles(conn, who, "alice", "what do we pay staff engineers")
        assert knowledge._semantic(conn, who("erin"), "how do I bake sourdough bread", 30) == []  # off-topic: nothing forced
    finally:
        embeddings.use(None)
        conn.execute("DELETE FROM chunk_vectors")
        knowledge._bump_vectors(conn)
        conn.commit()


class FakeReranker:
    name = "fake-reranker"

    def __init__(self, favourite="", broken=False):
        self.favourite, self.broken, self.seen = favourite, broken, []

    def scores(self, query, passages):
        if self.broken:
            raise RuntimeError("reranker unavailable")
        self.seen += passages
        return [1.0 if p.startswith(self.favourite) else 0.0 for p in passages]


def test_reranker_reorders_only_what_the_user_may_read(conn, who, fake):
    q = "vacation policy"
    before = titles(conn, who, "erin", q)
    assert len(before) > 1
    rr = FakeReranker(favourite=before[-1])
    embeddings.use_reranker(rr)
    try:
        assert titles(conn, who, "erin", q)[0] == before[-1]
        assert not any("Salary" in p or "Falcon" in p for p in rr.seen)      # never shown restricted passages
        embeddings.use_reranker(FakeReranker(broken=True))
        assert titles(conn, who, "erin", q) == before                         # failure keeps first-pass order
    finally:
        embeddings.use_reranker(None)


def test_results_are_graded_strong_or_weak(conn, who):
    assert knowledge.search(conn, who("erin"), "Paid Time Off Policy")[0]["match"] == "strong"
    hits = knowledge.search(conn, who("erin"), "when is the next policy rocket launch")
    assert hits and all(h["match"] == "weak" for h in hits)
