"""Company knowledge: ingest documents with an ACL, and permission-filtered retrieval.

Search is hybrid: keyword (SQLite FTS5) plus semantic (embeddings), fused. Both
halves only ever consider chunks of documents the asking user may read.
"""
from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading

import numpy as np

from . import embeddings, guardrails
from .access import Principal, can_read_clause
from .config import settings

log = logging.getLogger("company_brain.knowledge")
CANDIDATES = 30  # how many results each half contributes before fusion
RERANK_TOP = 12  # how many fused candidates the reranker re-orders

_STOP = set(
    "a an and are as at be but by can do does for from has have how i in is it its me my of on or our "
    "so that the their there this to was we what when where which who why will with you your".split()
)
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_'\-]*")
_ALNUM = re.compile(r"[A-Za-z0-9]+")
CHUNK_CHARS = 1200
ACL_KINDS = {"everyone", "team", "role", "user", "email", "group"}


def chunk(body: str) -> list[str]:
    """Split on paragraphs, packing them into chunks of roughly CHUNK_CHARS."""
    chunks: list[str] = []
    current = ""
    for para in re.split(r"\n\s*\n", body.strip()):
        para = para.strip()
        if not para:
            continue
        while len(para) > CHUNK_CHARS:  # a single very long paragraph
            if current:
                chunks.append(current)
                current = ""
            chunks.append(para[:CHUNK_CHARS])
            para = para[CHUNK_CHARS:]
        if current and len(current) + len(para) + 2 > CHUNK_CHARS:
            chunks.append(current)
            current = para
        else:
            current = f"{current}\n\n{para}" if current else para
    if current:
        chunks.append(current)
    return chunks


def add_document(
    conn: sqlite3.Connection,
    *,
    title: str,
    body: str,
    classification: int,
    owner_id: int | None,
    acl: list[tuple[str, str]],
    source: str = "",
    connector: str = "",
    external_id: str | None = None,
    url: str = "",
    external_version: str = "",
    changed_at: str = "",
) -> int:
    """Store a document, its ACL and its search index in one transaction."""
    flagged = int(guardrails.looks_like_injection(body) or guardrails.looks_like_injection(title))
    cur = conn.execute(
        "INSERT INTO documents (title, body, source, classification, owner_id, flagged, "
        "connector, external_id, url, external_version, synced_at, changed_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CASE WHEN ? = '' THEN NULL ELSE datetime('now') END, "
        "CASE WHEN ? = '' THEN strftime('%Y-%m-%dT%H:%M:%S', 'now') ELSE ? END)",
        (title, body, source, classification, owner_id, flagged, connector, external_id, url,
         external_version, connector, changed_at, changed_at),
    )
    doc_id = cur.lastrowid
    _write_acl(conn, doc_id, acl)
    _index(conn, doc_id, title, body)
    conn.commit()
    return doc_id


def _write_acl(conn: sqlite3.Connection, doc_id: int, acl: list[tuple[str, str]]) -> None:
    for kind, _ in acl:
        if kind not in ACL_KINDS:
            raise ValueError(f"unknown ACL kind: {kind}")
    conn.execute("DELETE FROM document_acl WHERE doc_id = ?", (doc_id,))
    for kind, ref in set(acl):
        ref = "" if kind == "everyone" else str(ref)
        if kind in ("email", "group"):
            ref = ref.lower()
        conn.execute("INSERT OR IGNORE INTO document_acl (doc_id, kind, ref) VALUES (?, ?, ?)", (doc_id, kind, ref))


def _index(conn: sqlite3.Connection, doc_id: int, title: str, body: str) -> None:
    _drop_index(conn, doc_id)
    chunk_ids, texts = [], []
    for i, text in enumerate(chunk(body)):
        cur = conn.execute(
            "INSERT INTO chunks_fts (text, title, doc_id, ord) VALUES (?, ?, ?, ?)", (text, title, doc_id, i)
        )
        chunk_ids.append(cur.lastrowid)
        texts.append(f"{title}\n{text}")
    _store_vectors(conn, doc_id, chunk_ids, texts)


def _drop_index(conn: sqlite3.Connection, doc_id: int) -> None:
    conn.execute("DELETE FROM chunks_fts WHERE doc_id = ?", (doc_id,))
    if conn.execute("DELETE FROM chunk_vectors WHERE doc_id = ?", (doc_id,)).rowcount:
        _bump_vectors(conn)


def _bump_vectors(conn: sqlite3.Connection) -> None:
    conn.execute(
        "INSERT INTO index_state (key, value) VALUES ('vectors', 1) "
        "ON CONFLICT (key) DO UPDATE SET value = value + 1"
    )


def _store_vectors(conn: sqlite3.Connection, doc_id: int, chunk_ids: list[int], texts: list[str]) -> None:
    """Embed chunks. On any failure the document is still keyword-searchable and
    backfill() will pick the missing vectors up later."""
    embedder = embeddings.get()
    if embedder is None or not chunk_ids:
        return
    try:
        vectors = embedder.embed_passages(texts)
    except Exception:
        log.exception("Embedding failed for document %s; it stays keyword-searchable", doc_id)
        return
    conn.executemany(
        "INSERT OR REPLACE INTO chunk_vectors (chunk_id, doc_id, model, vec) VALUES (?, ?, ?, ?)",
        [(cid, doc_id, embedder.name, v.astype(np.float32).tobytes()) for cid, v in zip(chunk_ids, vectors)],
    )
    _bump_vectors(conn)


def backfill(conn: sqlite3.Connection, batch: int = 64) -> int:
    """Embed every chunk that has no vector for the current model (after turning
    semantic search on, changing model, or an earlier embedding failure)."""
    embedder = embeddings.get()
    if embedder is None:
        return 0
    if conn.execute("DELETE FROM chunk_vectors WHERE model != ?", (embedder.name,)).rowcount:
        _bump_vectors(conn)
        conn.commit()
    done = 0
    while True:
        rows = conn.execute(
            "SELECT f.rowid AS chunk_id, f.doc_id, f.title, f.text FROM chunks_fts f "
            "LEFT JOIN chunk_vectors v ON v.chunk_id = f.rowid WHERE v.chunk_id IS NULL LIMIT ?",
            (batch,),
        ).fetchall()
        if not rows:
            return done
        vectors = embedder.embed_passages([f"{r['title']}\n{r['text']}" for r in rows])
        conn.executemany(
            "INSERT OR REPLACE INTO chunk_vectors (chunk_id, doc_id, model, vec) VALUES (?, ?, ?, ?)",
            [(r["chunk_id"], int(r["doc_id"]), embedder.name, v.astype(np.float32).tobytes()) for r, v in zip(rows, vectors)],
        )
        _bump_vectors(conn)
        conn.commit()
        done += len(rows)


def index_status(conn: sqlite3.Connection) -> dict:
    embedder = embeddings.get()
    total = conn.execute("SELECT COUNT(*) AS n FROM chunks_fts").fetchone()["n"]
    embedded = (
        conn.execute("SELECT COUNT(*) AS n FROM chunk_vectors WHERE model = ?", (embedder.name,)).fetchone()["n"]
        if embedder
        else 0
    )
    return {
        "mode": "semantic + keyword" if embedder else "keyword only",
        "model": embedder.name if embedder else "",
        "reranker": getattr(embeddings.reranker(), "name", "") if embedder else "",
        "chunks": total,
        "embedded": embedded,
    }


def refresh_external(
    conn: sqlite3.Connection,
    doc_id: int,
    *,
    acl: list[tuple[str, str]],
    classification: int,
    url: str,
    title: str | None = None,
    body: str | None = None,
    external_version: str | None = None,
    changed_at: str | None = None,
) -> None:
    """Re-apply what the source system says about a connector document. The ACL is
    always replaced; the content only when it changed. Marks the document fresh."""
    if body is not None:
        flagged = int(guardrails.looks_like_injection(body) or guardrails.looks_like_injection(title or ""))
        conn.execute(
            "UPDATE documents SET title = ?, body = ?, flagged = ?, external_version = ? WHERE id = ?",
            (title, body, flagged, external_version or "", doc_id),
        )
        _index(conn, doc_id, title or "", body)
    _write_acl(conn, doc_id, acl)
    conn.execute(
        "UPDATE documents SET classification = ?, url = ?, synced_at = datetime('now'), changed_at = COALESCE(?, changed_at) WHERE id = ?",
        (classification, url, changed_at or None, doc_id),
    )
    conn.commit()


def delete_document(conn: sqlite3.Connection, doc_id: int) -> None:
    _drop_index(conn, doc_id)
    conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
    conn.commit()


def _fts_query(query: str) -> str | None:
    words = [w.lower() for w in _WORD.findall(query)]
    terms = [w for w in words if w not in _STOP and len(w) > 1] or words
    if not terms:
        return None
    # Each term is quoted, so user text can never be interpreted as FTS syntax.
    return " OR ".join('"' + t.replace('"', "") + '"' for t in dict.fromkeys(terms[:24]))


_ROW_SQL = """
    SELECT f.rowid AS chunk_id, d.id AS doc_id, d.title, d.classification, d.flagged, d.source, d.url,
           d.connector, COALESCE(d.changed_at, d.created_at) AS changed_at, f.text AS text
    FROM chunks_fts f
    JOIN documents d ON d.id = f.doc_id
"""


def _keyword(conn: sqlite3.Connection, p: Principal, query: str, limit: int) -> list[dict]:
    match = _fts_query(query)
    if match is None:
        return []
    clause, params = can_read_clause(p, "d")
    rows = conn.execute(
        f"{_ROW_SQL} WHERE chunks_fts MATCH ? AND {clause} ORDER BY bm25(chunks_fts, 1.0, 2.0) LIMIT ?",
        [match, *params, limit],
    ).fetchall()
    return [dict(r) for r in rows]


_vector_cache: dict = {"key": None, "ids": np.zeros(0, dtype=np.int64), "matrix": np.zeros((0, 0), dtype=np.float32)}
_vector_lock = threading.Lock()


def _vectors(conn: sqlite3.Connection, model: str) -> tuple[np.ndarray, np.ndarray]:
    """All vectors for `model` as (sorted chunk ids, matrix), cached in memory and
    reloaded whenever the stored set changes (including from another process)."""
    row = conn.execute("SELECT value FROM index_state WHERE key = 'vectors'").fetchone()
    key = (settings.db_path, model, row["value"] if row else 0)
    with _vector_lock:
        if _vector_cache["key"] != key:
            rows = conn.execute(
                "SELECT chunk_id, vec FROM chunk_vectors WHERE model = ? ORDER BY chunk_id", (model,)
            ).fetchall()
            ids = np.array([r["chunk_id"] for r in rows], dtype=np.int64)
            matrix = (
                np.frombuffer(b"".join(r["vec"] for r in rows), dtype=np.float32).reshape(len(rows), -1)
                if rows
                else np.zeros((0, 0), dtype=np.float32)
            )
            _vector_cache.update(key=key, ids=ids, matrix=matrix)
        return _vector_cache["ids"], _vector_cache["matrix"]


def _semantic(conn: sqlite3.Connection, p: Principal, query: str, limit: int) -> list[tuple[int, float]]:
    """(chunk id, similarity) ranked by meaning, considering ONLY chunks of documents `p` may
    read: the permitted set is selected in SQL first, and similarity is computed
    over those rows alone. Returns [] when semantic search is unavailable."""
    embedder = embeddings.get()
    if embedder is None:
        return []
    ids, matrix = _vectors(conn, embedder.name)
    if len(ids) == 0:
        return []
    clause, params = can_read_clause(p, "d")
    allowed = np.array(
        [
            r["chunk_id"]
            for r in conn.execute(
                f"SELECT v.chunk_id FROM chunk_vectors v JOIN documents d ON d.id = v.doc_id "
                f"WHERE v.model = ? AND {clause}",
                [embedder.name, *params],
            )
        ],
        dtype=np.int64,
    )
    if len(allowed) == 0:
        return []
    pos = np.searchsorted(ids, allowed)
    ok = (pos < len(ids)) & (ids[np.minimum(pos, len(ids) - 1)] == allowed)
    pos, allowed = pos[ok], allowed[ok]
    if len(allowed) == 0:
        return []
    try:
        q = embedder.embed_query(query)
    except Exception:
        log.exception("Query embedding failed; using keyword results only")
        return []
    scores = matrix[pos] @ q
    order = np.argsort(-scores)[:limit]
    return [(int(allowed[i]), float(scores[i])) for i in order if scores[i] >= settings.semantic_min_score]


def _stem(word: str) -> str:
    """Crude stemmer, enough to line query words up with document words."""
    for suffix in ("ing", "ed", "es", "s"):
        if len(word) > len(suffix) + 2 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


def _keyword_strength(query: str, rows: list[dict]) -> dict[int, float]:
    """How much of the query each keyword hit really covers, from 0 to 1, with rare
    words counting for more than common ones. A passage that merely shares a word
    like "company" scores low; one containing an exact identifier scores high.
    Word rarity is measured over these (already permission-filtered) hits only."""
    # Split on anything non-alphanumeric, as the full-text index does ("fleet-controller" -> fleet, controller).
    words = [w.lower() for w in _ALNUM.findall(query)]
    terms = list(dict.fromkeys(_stem(w) for w in words if w not in _STOP and len(w) > 1))
    if not terms or not rows:
        return {}
    tokens = {r["chunk_id"]: {_stem(w.lower()) for w in _ALNUM.findall(f"{r['title']} {r['text']}")} for r in rows}
    n = len(rows)
    weight = {t: math.log(1 + n / (1 + sum(t in toks for toks in tokens.values()))) for t in terms}
    total = sum(weight.values())
    return {cid: sum(weight[t] for t in terms if t in toks) / total for cid, toks in tokens.items()}


def search(conn: sqlite3.Connection, p: Principal, query: str, k: int = 6) -> list[dict]:
    """Hybrid search over ONLY the documents `p` may read.

    The permission predicate is applied inside every query that selects
    candidates, so unauthorised passages are never ranked, returned, or loaded.

    Ranking: each candidate is scored partly on meaning (similarity to the
    question) and partly on keyword strength, so a paraphrased question finds the
    right policy and an exact term such as an error code or project name still
    wins on precision. Without an embedder this is plain keyword (BM25) search.
    """
    keyword = _keyword(conn, p, query, CANDIDATES)
    semantic = _semantic(conn, p, query, CANDIDATES)
    strength = _keyword_strength(query, keyword)
    similarity = dict(semantic)

    def graded(rows: list[dict]) -> list[dict]:
        # "strong" = clearly about the question; "weak" = shares a word or a loose theme.
        for r in rows:
            cid = r["chunk_id"]
            r["match"] = "strong" if similarity.get(cid, 0.0) >= 0.6 or strength.get(cid, 0.0) >= 0.6 else "weak"
        return rows

    if not semantic:
        return graded(keyword[:k])

    floor = settings.semantic_min_score
    # Scale similarity so that only a clearly relevant best match reaches 1.0.
    ceiling = max(semantic[0][1], floor + 0.1)
    # Keyword strength weighs slightly more, so a passage containing every query
    # term (an exact name or code) beats a passage that is only similar in meaning.
    score = {cid: 0.45 * (sim - floor) / (ceiling - floor) for cid, sim in semantic}
    for cid, s in strength.items():
        score[cid] = score.get(cid, 0.0) + 0.55 * s
    reranker = embeddings.reranker()
    top = [cid for cid in sorted(score, key=score.get, reverse=True) if score[cid] > 0][: max(k, RERANK_TOP) if reranker else k]
    if not top:
        return graded(keyword[:k])

    # Load the winners, with the permission predicate applied once more.
    clause, params = can_read_clause(p, "d")
    rows = conn.execute(
        f"{_ROW_SQL} WHERE f.rowid IN ({','.join('?' * len(top))}) AND {clause}", [*top, *params]
    ).fetchall()
    by_id = {r["chunk_id"]: dict(r) for r in rows}
    hits = [by_id[c] for c in top if c in by_id]
    if reranker and len(hits) > 1:
        # Second pass: a model that reads question and passage together settles close calls
        # (e.g. "vacation policy" vs two documents with "Policy" in the title). It only ever
        # sees passages already selected for this user.
        try:
            order = reranker.scores(query, [f"{h['title']}\n{h['text']}" for h in hits])
            hits = [h for _, h in sorted(zip(order, hits), key=lambda pair: -pair[0])]
        except Exception:
            log.exception("Reranking failed; keeping first-pass order")
    return graded(hits[:k])


def get_document(conn: sqlite3.Connection, p: Principal, doc_id: int) -> dict | None:
    """Return the document, or None if it does not exist OR `p` may not read it.
    Callers must not distinguish the two cases: that would confirm a restricted
    document exists."""
    clause, params = can_read_clause(p, "d")
    row = conn.execute(
        f"SELECT d.* FROM documents d WHERE d.id = ? AND {clause}", [doc_id, *params]
    ).fetchone()
    return dict(row) if row else None


def list_documents(conn: sqlite3.Connection, p: Principal) -> list[dict]:
    clause, params = can_read_clause(p, "d")
    rows = conn.execute(
        f"SELECT d.id, d.title, d.source, d.classification, d.flagged, d.owner_id, d.created_at, d.url, d.connector "
        f"FROM documents d WHERE {clause} ORDER BY d.created_at DESC, d.id DESC",
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def exists(conn: sqlite3.Connection, doc_id: int) -> bool:
    return conn.execute("SELECT 1 FROM documents WHERE id = ?", (doc_id,)).fetchone() is not None
