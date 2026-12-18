"""Signed receipts for work done between two companies, so a later disagreement can be settled
without trusting either company's database.

    uv run python -m app.receipts check ours.json [theirs.json]

What a receipt is
  When this company answers a partner's question, records a partner's request, or decides a
  request, it signs a small statement: what kind of event, for which message, SHA-256 hashes
  of the question and the answer, the outcome, and when. The partner checks it, stores it,
  and signs back an acknowledgement. Each side ends up holding the same statement with both
  signatures.

What that proves, and to whom
  * The issuer cannot later deny the answer or decision: its signature is on the hash.
  * The receiver cannot later deny having received it: its acknowledgement is on the receipt.
  * Neither can quietly drop or reorder history: an issuer's receipts to one partner are
    numbered and each names the one before it, and the partner holds copies. A receipt the
    partner holds that the issuer no longer has is proof the issuer once made it.
  * Receipts hold hashes, not content. To prove what was said you produce the text and show
    that it hashes to the signed value; nothing confidential sits in the receipt log.
  * The network in between cannot alter a message unnoticed: the hashes would not match.

Forwarding: when a company passes a partner's question on to its own partner, the receipt it
gives the asker names ("via") the receipt it got from that partner, and both name the path the
question took. Each link is signed by the company that made it, so the chain can be followed
hop by hop: the asker holds the middle company's receipt, the middle company holds the source's.

What it does not prove: that an answer was true, when something really happened (the time is
the issuer's own clock), or anything if a private key is stolen. Keys are exchanged by the
two administrators out of band; a receipt from a partner with no key on file is not accepted.

check() needs no database and no network, so a third party can run it on two exported files.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import sys
import time

from . import audit, federation

TRAILER = "\n\n--signed-receipt--\n"
ACK_PREFIX = "receipt-ack:"
KINDS = ("answer", "request_received", "request_decided")


def canon(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(text: str) -> str:
    return hashlib.sha256(text.strip().encode()).hexdigest()


def _id(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def _encode(body: bytes, signature: str) -> str:
    return base64.urlsafe_b64encode(body).decode() + "." + signature


def _decode(token: str) -> tuple[bytes, str, dict]:
    encoded, _, signature = token.strip().partition(".")
    body = base64.urlsafe_b64decode(encoded.encode())
    parsed = json.loads(body)
    if not isinstance(parsed, dict) or len(token) > 4000:
        raise ValueError("not a receipt")
    return body, signature, parsed


def split(text: str) -> tuple[str, str | None]:
    """Separate a message from the receipt attached to it, if any."""
    head, sep, token = text.rpartition(TRAILER)
    return (head, token.strip()) if sep else (text, None)


# ---------------------------------------------------------------- issuing (the side that answered or decided)

def issue(conn: sqlite3.Connection, partner: sqlite3.Row, kind: str, exchange: str, *, question_sha256: str = "", answer: str = "",
          outcome: str = "", reference: str = "", extra: dict | None = None) -> str:
    """Sign a receipt for one event and return it in wire form. Asking twice for the same event returns the same receipt."""
    for _ in range(5):
        had = conn.execute("SELECT body, signature FROM receipts WHERE role = 'issued' AND partner_id = ? AND exchange = ? AND kind = ?",
                           (partner["id"], exchange, kind)).fetchone()
        if had:
            return _encode(had["body"].encode(), had["signature"])
        last = conn.execute("SELECT id, seq FROM receipts WHERE role = 'issued' AND partner_id = ? ORDER BY seq DESC LIMIT 1", (partner["id"],)).fetchone()
        body = canon({**(extra or {}), "v": 1, "kind": kind, "issuer_key": federation.public_key(conn), "counterparty_key": partner["public_key"] or "",
                      "seq": (last["seq"] + 1) if last else 1, "prev": last["id"] if last else "", "exchange": exchange,
                      "question_sha256": question_sha256, "answer_sha256": digest(answer) if answer else "", "outcome": outcome,
                      "reference": reference, "issued_at": int(time.time())})
        signature = federation.sign(conn, body)
        try:
            conn.execute("INSERT INTO receipts (id, role, partner_id, kind, seq, prev, exchange, body, signature) VALUES (?, 'issued', ?, ?, ?, ?, ?, ?, ?)",
                         (_id(body), partner["id"], kind, (last["seq"] + 1) if last else 1, last["id"] if last else "", exchange, body.decode(), signature))
            conn.commit()
            return _encode(body, signature)
        except sqlite3.IntegrityError:
            conn.rollback()  # another worker took that number; look again
    raise RuntimeError("could not number a receipt")


def accept_ack(conn: sqlite3.Connection, partner: sqlite3.Row, text: str) -> bool:
    """The partner's signed acknowledgement of a receipt we issued."""
    try:
        body, signature, ack = _decode(text.strip()[len(ACK_PREFIX):])
    except (ValueError, TypeError):
        return False
    if ack.get("kind") != "ack" or not partner["public_key"] or not federation.verify(partner["public_key"], body, signature):
        audit.log(conn, None, "receipt_rejected", partner=partner["name"], reason="acknowledgement not signed by them")
        return False
    done = conn.execute("UPDATE receipts SET counter_body = ?, counter_signature = ? WHERE id = ? AND role = 'issued' AND partner_id = ? AND counter_signature = ''",
                        (body.decode(), signature, str(ack.get("receipt")), partner["id"])).rowcount
    conn.commit()
    return bool(done)


# ---------------------------------------------------------------- receiving (the side that asked)

def accept(conn: sqlite3.Connection, partner: sqlite3.Row, token: str, *, exchange: str, question_sha256: str | None = None,
           answer: str | None = None) -> tuple[str, str | None, dict | None]:
    """Check a receipt a partner attached to its message. Returns (status, acknowledgement to send back or None, the receipt if verified).
    status is "verified", "unverified" (no key on file for them) or "invalid: <why>"."""
    def bad(why: str):
        audit.log(conn, None, "receipt_rejected", partner=partner["name"], reason=why, exchange=exchange)
        return f"invalid: {why}", None, None

    if not partner["public_key"]:
        return "unverified", None, None
    try:
        body, signature, r = _decode(token)
    except (ValueError, TypeError):
        return bad("it could not be read")
    ours = federation.public_key(conn)
    if not federation.verify(partner["public_key"], body, signature) or r.get("issuer_key") != partner["public_key"]:
        return bad("it is not signed by them")
    if r.get("v") != 1 or r.get("kind") not in KINDS or r.get("counterparty_key") not in ("", ours):
        return bad("it is not a receipt made out to us")
    if r.get("exchange") != exchange:
        return bad("it is for a different message")
    if question_sha256 is not None and r.get("question_sha256") != question_sha256:
        return bad("the question it names is not the one we sent")
    if answer is not None and r.get("answer_sha256") != digest(answer):
        return bad("the message it names is not the one that arrived")
    ack_body = canon({"v": 1, "kind": "ack", "receipt": _id(body), "signer_key": ours, "at": int(time.time())})
    ack_signature = federation.sign(conn, ack_body)
    conn.execute("INSERT OR IGNORE INTO receipts (id, role, partner_id, kind, seq, prev, exchange, body, signature, counter_body, counter_signature) "
                 "VALUES (?, 'received', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                 (_id(body), partner["id"], r["kind"], int(r.get("seq") or 0), str(r.get("prev") or ""), exchange, body.decode(), signature,
                  ack_body.decode(), ack_signature))
    conn.commit()
    return "verified", ACK_PREFIX + _encode(ack_body, ack_signature), {**r, "id": _id(body)}


# ---------------------------------------------------------------- export and checking

def bundle(conn: sqlite3.Connection, partner: sqlite3.Row) -> dict:
    """Everything this company holds about its exchanges with one partner, ready to hand to anyone."""
    def rows(role: str) -> list[dict]:
        return [{"id": r["id"], "body": r["body"], "signature": r["signature"], "counter_body": r["counter_body"], "counter_signature": r["counter_signature"]}
                for r in conn.execute("SELECT * FROM receipts WHERE role = ? AND partner_id = ? ORDER BY seq, created_at", (role, partner["id"]))]

    return {"format": "company-brain-receipts-1", "our_key": federation.public_key(conn), "partner": partner["name"], "partner_key": partner["public_key"] or "",
            "issued": rows("issued"), "received": rows("received")}


def counts(conn: sqlite3.Connection, partner_id: int) -> dict:
    row = conn.execute("SELECT COALESCE(SUM(role = 'issued'), 0) AS issued, COALESCE(SUM(role = 'issued' AND counter_signature != ''), 0) AS acknowledged, "
                       "COALESCE(SUM(role = 'received'), 0) AS received FROM receipts WHERE partner_id = ?", (partner_id,)).fetchone()
    return dict(row)


def _check_side(b: dict, problems: list[str], notes: list[str], who: str) -> None:
    expected_seq, previous = 1, ""
    for r in b["issued"]:
        body = r["body"].encode()
        tag = f"{who} issued receipt {r['id'][:12]}"
        if _id(body) != r["id"] or not federation.verify(b["our_key"], body, r["signature"]):
            problems.append(f"{tag}: its signature or contents do not check out")
            continue
        parsed = json.loads(body)
        if parsed.get("seq") != expected_seq or parsed.get("prev") != previous:
            problems.append(f"{tag}: numbered {parsed.get('seq')} where {expected_seq} was expected; a receipt before it is missing or was changed")
        expected_seq, previous = int(parsed.get("seq") or 0) + 1, r["id"]
        if r["counter_signature"]:
            ack = r["counter_body"].encode()
            if not federation.verify(b["partner_key"], ack, r["counter_signature"]) or json.loads(ack).get("receipt") != r["id"]:
                problems.append(f"{tag}: the partner's acknowledgement on it is not genuine")
        else:
            notes.append(f"{tag}: not acknowledged by the partner (they may never have received it)")
    last_seq = 0
    for r in b["received"]:
        body = r["body"].encode()
        tag = f"{who} holds receipt {r['id'][:12]}"
        if _id(body) != r["id"] or not b["partner_key"] or not federation.verify(b["partner_key"], body, r["signature"]):
            problems.append(f"{tag}: it is not signed by the partner")
            continue
        ack = r["counter_body"].encode()
        if not federation.verify(b["our_key"], ack, r["counter_signature"]) or json.loads(ack).get("receipt") != r["id"]:
            problems.append(f"{tag}: its acknowledgement is not genuine")
        seq = int(json.loads(body).get("seq") or 0)
        if seq != last_seq + 1:
            notes.append(f"{tag}: numbered {seq} after {last_seq}; {who} never received the ones in between")
        last_seq = seq


def check(ours: dict, theirs: dict | None = None) -> dict:
    """Verify one company's exported receipts, or two companies' exports against each other. Pure: no database, no network."""
    problems: list[str] = []
    notes: list[str] = []
    _check_side(ours, problems, notes, "A")
    if theirs is not None:
        if theirs.get("our_key") != ours.get("partner_key") or theirs.get("partner_key") != ours.get("our_key"):
            problems.append("The two files are not each other's counterpart: the keys do not match.")
        else:
            _check_side(theirs, problems, notes, "B")
            for issuer, holder, a, b in (("A", "B", ours, theirs), ("B", "A", theirs, ours)):
                issued = {r["id"]: r for r in a["issued"]}
                for r in b["received"]:
                    if r["id"] not in issued and federation.verify(a["our_key"], r["body"].encode(), r["signature"]):
                        problems.append(f"{holder} holds receipt {r['id'][:12]}, genuinely signed by {issuer}, that {issuer}'s own records no longer contain")
                held = {r["id"] for r in b["received"]}
                for rid, r in issued.items():
                    if r["counter_signature"] and rid not in held:
                        problems.append(f"{holder} acknowledged receipt {rid[:12]} but {holder}'s own records no longer contain it")
    return {"ok": not problems, "problems": problems, "notes": notes,
            "counts": {"issued": len(ours["issued"]), "acknowledged": sum(1 for r in ours["issued"] if r["counter_signature"]), "received": len(ours["received"])}}


def proves(receipt_body: str, *, question: str | None = None, answer: str | None = None) -> bool:
    """Does this text match what the receipt signed? Used to show what was actually said."""
    r = json.loads(receipt_body)
    return (question is None or r.get("question_sha256") == digest(question)) and (answer is None or r.get("answer_sha256") == digest(answer))


def main() -> None:
    if len(sys.argv) < 3 or sys.argv[1] != "check":
        sys.exit(__doc__)
    files = [json.load(open(path)) for path in sys.argv[2:4]]
    result = check(*files)
    print(json.dumps(result, indent=2))
    sys.exit(0 if result["ok"] else 1)


if __name__ == "__main__":
    main()
