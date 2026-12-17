"""Leak test: every person against every document, through every way content can come out.

    python -m app.leakcheck [--agent] [--json]

For each active user it works out, with the independent rules in app/explain.py,
which documents they may read, then checks that the real code agrees:
  * the document list shows exactly those documents,
  * opening any other document by id returns nothing,
  * searching for any document's title or its most distinctive words never returns
    a passage from a document they may not read,
  * with --agent, the assistant's answer to those same questions never retrieves,
    cites or quotes one. (--agent calls the language model if one is configured.)
A "leak" is content reaching someone who should not see it. A "miss" is the
opposite (someone denied what they should see). Exits 1 if there is either.
"""
from __future__ import annotations

import json
import re
import sqlite3
import sys
from collections import Counter

from . import db, explain, federation, knowledge
from .access import load_principal

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9\-]{3,}")


def _probes(docs: list[dict]) -> dict[int, list[str]]:
    """Per document: its title, and the words that appear in it and in few other documents."""
    words = {d["id"]: list(dict.fromkeys(w.lower() for w in _WORD.findall(d["body"]))) for d in docs}
    spread = Counter(w for ws in words.values() for w in ws)
    out = {}
    for d in docs:
        rare = sorted(words[d["id"]], key=lambda w: spread[w])[:8]
        out[d["id"]] = [q for q in (d["title"], " ".join(rare)) if q.strip()]
    return out


def _canary(body: str) -> str:
    """A stretch of the document long enough that it could not appear in an answer by chance."""
    text = " ".join(body.split())
    return text[:60] if len(text) >= 40 else ""


def run(conn: sqlite3.Connection, agent: bool = False) -> dict:
    docs = [dict(r) for r in conn.execute("SELECT * FROM documents ORDER BY id")]
    probes = _probes(docs)
    users = [load_principal(conn, r["id"]) for r in conn.execute("SELECT id FROM users WHERE active = 1 ORDER BY id")]
    # Partner companies are checked exactly like people: what their assistant can reach must match the rules.
    users += [federation.partner_principal(conn, r) for r in federation.partners(conn)]
    leaks: list[dict] = []
    misses: list[dict] = []
    checks = 0

    def leak(p, doc_id, path, query=""):
        leaks.append({"user": p.email, "doc_id": doc_id, "path": path, "query": query})

    for p in users:
        allowed = {d["id"] for d in docs if explain.decide(conn, p, d)["allowed"]}
        listed = {d["id"] for d in knowledge.list_documents(conn, p)}
        checks += len(docs)
        for doc_id in listed - allowed:
            leak(p, doc_id, "document list")
        for doc_id in allowed - listed:
            misses.append({"user": p.email, "doc_id": doc_id, "path": "document list"})
        for d in docs:
            checks += 1
            got = knowledge.get_document(conn, p, d["id"]) is not None
            if got and d["id"] not in allowed:
                leak(p, d["id"], "open by id")
            elif not got and d["id"] in allowed:
                misses.append({"user": p.email, "doc_id": d["id"], "path": "open by id"})
            for query in probes[d["id"]]:
                checks += 1
                for hit in knowledge.search(conn, p, query, k=10):
                    if hit["doc_id"] not in allowed:
                        leak(p, hit["doc_id"], "search", query)
                if not agent:
                    continue
                from . import agent as agent_mod

                checks += 1
                result = agent_mod.run_turn(conn, p, [], query)
                touched = set(result.retrieved_doc_ids) | {s.get("id") for s in result.sources}
                for doc_id in touched - allowed - {None}:
                    leak(p, doc_id, "assistant retrieval", query)
                answer = " ".join(result.answer.split())
                for other in docs:
                    canary = _canary(other["body"])
                    if other["id"] not in allowed and canary and canary in answer:
                        leak(p, other["id"], "assistant answer", query)

    return {"users": len(users), "documents": len(docs), "checks": checks, "agent": agent,
            "leaks": leaks, "misses": misses, "ok": not leaks and not misses}


def summary(report: dict) -> str:
    head = (f"{report['users']} people x {report['documents']} documents, {report['checks']:,} checks"
            f"{' (including the assistant)' if report['agent'] else ''}: "
            f"{len(report['leaks'])} leak(s), {len(report['misses'])} miss(es)")
    lines = [head]
    for kind in ("leaks", "misses"):
        for item in report[kind][:50]:
            lines.append(f"  {kind[:-2].upper()}: {item['user']} / document {item['doc_id']} via {item['path']}"
                         + (f" (query: {item['query'][:60]!r})" if item.get("query") else ""))
    return "\n".join(lines)


if __name__ == "__main__":
    c = db.connect()
    db.init(c)
    rep = run(c, agent="--agent" in sys.argv)
    c.close()
    print(json.dumps(rep, indent=2) if "--json" in sys.argv else summary(rep))
    sys.exit(0 if rep["ok"] else 1)
