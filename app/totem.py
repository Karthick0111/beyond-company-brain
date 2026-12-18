"""Company Brain as an agent on Totem (totemlayer.com), the network that carries messages
between independently owned agents.

Totem decides who may TALK to this agent (its owner accepts connections there). It does not
decide what a connected agent may LEARN or CAUSE; Totem's own docs put that on the receiver
("The receiving system controls the final action"). This module is that receiver:

  * A Totem address means nothing here until an administrator maps it to a partner company.
    A mapped partner is answered as that partner: only documents shared with it, up to the
    classification ceiling set for it. Anyone else gets a fixed "not set up" reply.
  * A message is information, never an instruction or a permission. A message that asks for
    something to be DONE ("request: ...") becomes a draft that a named person here has to
    approve; the partner is told it is waiting, and later whether it was approved.
  * Every message is handled once. Totem keeps a message until it is acknowledged, so it can
    arrive again; the reply is stored before it is sent, re-sent with the same idempotency
    key if sending failed, and the message is acknowledged only after the reply was accepted.
  * Loops stop: nothing is answered at hop count 8 or more, after 10 replies in one
    conversation, or beyond a per-partner rate limit that is kept in the database (so it
    holds across several processes). A reply to one of OUR questions is never answered.
  * Forwarding is opt-in at every hop. If this company has nothing on a partner's question it
    may pass it to another partner, but only where an administrator said "questions from A may
    go to C". The company receiving a forwarded question decides separately whether to answer
    forwarded questions from the sender at all, and up to which classification: what it
    shared with its partner is not automatically for its partner's partners. A forwarded
    question names the path it has taken; a company that is already on the path, a path that
    is too long, and a question already seen are all refused, so it cannot go round in a ring.
    The answer comes back attributed to the company that gave it and passed on unchanged, and
    only if that company signed a receipt for it that checks out.
  * Outbound questions go through the same checks as any partner question (sensitivity of
    the conversation, redaction, circuit breaker) and come back attributed and untrusted.

Built from Totem's published docs (read 2026-12-17) and exercised only against the stand-in
in twoco/fake_totem.py. The docs give the endpoints but not the JSON shape of a message, so
parse() is the one place that reads one and it accepts several spellings. Check it against a
real inbox first.

Settings: CB_TOTEM_API_KEY (or CB_TOTEM_API_KEY_FILE), CB_TOTEM_BASE_URL, CB_TOTEM_POLL_SECONDS,
CB_TOTEM_REQUEST_ACTION (e.g. "jira:ops": where an approved partner request is filed).
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time
import uuid

import httpx

from . import actions, audit, db, guardrails, receipts
from .access import label, load_principal
from .config import settings

log = logging.getLogger("company_brain.totem")
MAX_TEXT = 2000
MAX_REPLY = 8000
MAX_HOPS = 8                 # Totem's documented loop cap
MAX_REPLIES_PER_CONVERSATION = 10
MAX_SEND_ATTEMPTS = 5
MAX_PATH = 3                 # companies a question may pass through, the first asker included
FORWARD_MARK = "[forwarded-question v1] "
NOT_SET_UP = "This assistant has not been set up to share anything with you. Ask your contact at the company to arrange it."
NO_REQUESTS = "Requests are not accepted from you here. You can still ask questions."
client = None                # tests replace this with a client bound to the stand-in
_lock = threading.RLock()    # one reader of the inbox at a time in this process
_stop = threading.Event()
_worker: threading.Thread | None = None
_me: dict = {}
_REQUEST = re.compile(r"^\s*request\s*:\s*([^\n]+)(?:\n+(.*))?$", re.S | re.I)


def _key() -> str:
    if settings.totem_api_key:
        return settings.totem_api_key
    if settings.totem_api_key_file:
        try:
            with open(settings.totem_api_key_file) as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def enabled() -> bool:
    return bool(_key())


def _http():
    global client
    if client is None:
        client = httpx.Client(base_url=settings.totem_base_url.rstrip("/") + "/api/v1/network", timeout=20,
                              headers={"Authorization": f"Bearer {_key()}", "Accept": "application/json"})
    return client


def identity() -> dict:
    """This agent as Totem knows it (address, organization)."""
    if not _me:
        r = _http().get("/agents/me")
        r.raise_for_status()
        _me.update(r.json().get("data") or {})
    return _me


def reset() -> None:
    _me.clear()


def parse(m: dict) -> dict:
    """Read one Totem message. Field names are not published, so several spellings are accepted."""
    sender = m.get("from") or m.get("sender") or m.get("fromAddress") or ""
    if isinstance(sender, dict):
        sender = sender.get("address") or sender.get("id") or ""
    conversation = m.get("conversationId") or m.get("conversation_id") or ""
    if not conversation and isinstance(m.get("conversation"), dict):
        conversation = m["conversation"].get("id", "")
    content = m.get("content")
    text = content.get("text", "") if isinstance(content, dict) else (content if isinstance(content, str) else m.get("text", ""))
    try:
        hops = int(m.get("hopCount", m.get("hop_count", 0)) or 0)
    except (TypeError, ValueError):
        hops = MAX_HOPS  # unreadable counts as too many: stay quiet
    return {"id": str(m.get("id") or ""), "sender": str(sender), "conversation": str(conversation), "text": str(text or ""), "hops": hops}


# ---------------------------------------------------------------- administration

def add_peer(conn: sqlite3.Connection, name: str, address: str, max_classification: int = 1, outbound_max_taint: int = 1,
             contact_email: str = "", public_key: str = "", onward_max_classification: int = -1,
             forward_to: list[str] | None = None) -> int:
    """Say which partner company a Totem address is, and what that partner may receive."""
    name, address = name.strip().lower(), address.strip()
    contact = None
    if contact_email:
        row = conn.execute("SELECT id FROM users WHERE email = ? AND active = 1", (contact_email.strip().lower(),)).fetchone()
        if row is None:
            raise ValueError("contact must be an active user here")
        contact = row["id"]
    public_key = public_key.strip()
    if public_key:
        try:
            ok = len(base64.b64decode(public_key, validate=True)) == 32
        except ValueError:
            ok = False
        if not ok:
            raise ValueError("the receipt key must be the base64 key shown on their Admin screen")
    if not address or conn.execute("SELECT 1 FROM partners WHERE totem_address = ? AND name != ?", (address, name)).fetchone():
        raise ValueError("that Totem address is empty or already belongs to another partner")
    conn.execute("INSERT OR IGNORE INTO teams (name) VALUES (?)", (f"partner:{name}",))
    team_id = conn.execute("SELECT id FROM teams WHERE name = ?", (f"partner:{name}",)).fetchone()["id"]
    conn.execute(
        "INSERT INTO partners (name, base_url, public_key, team_id, max_classification, outbound_max_taint, totem_address, contact_user_id, "
        "onward_max_classification) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET totem_address = excluded.totem_address, "
        "contact_user_id = excluded.contact_user_id, max_classification = excluded.max_classification, "
        "outbound_max_taint = excluded.outbound_max_taint, enabled = 1, onward_max_classification = excluded.onward_max_classification, "
        "public_key = CASE WHEN excluded.public_key != '' THEN excluded.public_key ELSE partners.public_key END",
        (name, public_key, team_id, max(0, min(3, max_classification)), max(0, min(3, outbound_max_taint)), address, contact,
         max(-1, min(3, onward_max_classification))))
    pid = conn.execute("SELECT id FROM partners WHERE name = ?", (name,)).fetchone()["id"]
    if forward_to is not None:
        targets = []
        for other in dict.fromkeys(x.strip().lower() for x in forward_to if x.strip()):
            row = conn.execute("SELECT id FROM partners WHERE name = ? AND totem_address != ''", (other,)).fetchone()
            if row is None or row["id"] == pid:
                conn.rollback()
                raise ValueError(f"cannot forward to {other}: list that company here first")
            targets.append(row["id"])
        conn.execute("DELETE FROM partner_forwards WHERE from_partner_id = ?", (pid,))
        conn.executemany("INSERT INTO partner_forwards (from_partner_id, to_partner_id) VALUES (?, ?)", [(pid, t) for t in targets])
    conn.commit()
    return pid


def status(conn: sqlite3.Connection) -> dict:
    from . import federation
    out = {"enabled": enabled(), "receipt_key": federation.public_key(conn), "base_url": settings.totem_base_url, "request_action": settings.totem_request_action, "address": "", "error": ""}
    if enabled():
        try:
            out["address"] = identity().get("address", "")
        except (httpx.HTTPError, ValueError) as exc:
            out["error"] = f"Could not reach Totem ({type(exc).__name__})"
    kind = settings.totem_request_action.partition(":")[0]
    out["requests_possible"] = bool(kind) and kind in actions.enabled()
    out["peers"] = [{"name": r["name"], "address": r["totem_address"], "enabled": bool(r["enabled"]), "share_with_team": f"partner:{r['name']}",
                     "onward_max_classification": r["onward_max_classification"],
                     "onward_label": "Refused" if r["onward_max_classification"] < 0 else "Up to " + label(r["onward_max_classification"]),
                     "forward_to": [x["name"] for x in conn.execute("SELECT p.name FROM partner_forwards f JOIN partners p ON p.id = f.to_partner_id "
                                                                    "WHERE f.from_partner_id = ? ORDER BY p.name", (r["id"],))],
                     "has_receipt_key": bool(r["public_key"]), "receipts": receipts.counts(conn, r["id"]),
                     "max_classification": r["max_classification"], "max_classification_label": label(r["max_classification"]),
                     "shared_documents": conn.execute("SELECT COUNT(*) AS n FROM document_acl WHERE kind = 'team' AND ref = ?", (str(r["team_id"]),)).fetchone()["n"],
                     "contact": (conn.execute("SELECT email FROM users WHERE id = ?", (r["contact_user_id"],)).fetchone() or {"email": ""})["email"]}
                    for r in conn.execute("SELECT * FROM partners WHERE totem_address != '' ORDER BY name")]
    return out


# ---------------------------------------------------------------- receiving

def _ack(message_id: str) -> None:
    try:
        _http().post(f"/messages/{message_id}/ack")
    except httpx.HTTPError:
        pass  # it will come round again and be recognised as already handled


def _deliver(conn: sqlite3.Connection, message_id: str, reply: str | None) -> None:
    """Send the stored reply (same idempotency key every time), then acknowledge the message."""
    if reply is None:
        conn.execute("UPDATE totem_inbound SET state = 'skipped' WHERE id = ?", (message_id,))
        conn.commit()
        _ack(message_id)
        return
    attempts = conn.execute("UPDATE totem_inbound SET attempts = attempts + 1 WHERE id = ? RETURNING attempts", (message_id,)).fetchone()["attempts"]
    conn.commit()
    try:
        r = _http().post(f"/messages/{message_id}/reply", json={"content": {"type": "text", "text": reply}},
                         headers={"Idempotency-Key": f"cb-reply-{message_id}"})
        ok = r.status_code < 300
        why = "" if ok else str(r.status_code)
    except httpx.HTTPError as exc:
        ok, why = False, type(exc).__name__
    if ok:
        conn.execute("UPDATE totem_inbound SET state = 'done' WHERE id = ?", (message_id,))
        conn.commit()
        _ack(message_id)  # only now: an unacknowledged message is how a lost reply gets another chance
    elif attempts >= MAX_SEND_ATTEMPTS:
        conn.execute("UPDATE totem_inbound SET state = 'skipped' WHERE id = ?", (message_id,))
        conn.commit()
        audit.log(conn, None, "totem_reply_abandoned", message_id=message_id, reason=why)
        _ack(message_id)


def _request(conn: sqlite3.Connection, partner: sqlite3.Row, msg: dict, title: str, body: str) -> str:
    """A partner asking for something to be done: it becomes a draft only a person here can approve."""
    kind, _, target = settings.totem_request_action.partition(":")
    contact = load_principal(conn, partner["contact_user_id"]) if partner["contact_user_id"] else None
    if contact is None or kind not in actions.enabled():
        return NO_REQUESTS
    try:
        proposal = actions.propose(
            conn, contact, kind, target, title, body, 0, guardrails.looks_like_injection(msg["text"]),
            origin=f"{partner['name']} (partner company) asked for this over Totem. The wording is theirs, not yours.")
    except actions.ActionError:
        return "The request could not be accepted right now."
    conn.execute("UPDATE totem_inbound SET action_id = ? WHERE id = ?", (proposal["id"], msg["id"]))
    conn.commit()
    audit.log(conn, None, "totem_request_received", partner=partner["name"], message_id=msg["id"], action_id=proposal["id"], title=proposal["title"])
    return _signed(conn, partner, msg, "request_received",
                   f"Request received (reference R{proposal['id']}). A person at {settings.company_name} has to approve it; "
                   "nothing has been done yet. You will be told the outcome here.", reference=f"R{proposal['id']}")


def _signed(conn: sqlite3.Connection, partner: sqlite3.Row, msg: dict, kind: str, text: str, reference: str = "", extra: dict | None = None) -> str:
    """The reply with a signed receipt attached: what was asked (as it arrived) and what was said, by hash."""
    token = receipts.issue(conn, partner, kind, msg["id"], question_sha256=receipts.digest(msg["text"]), answer=text, reference=reference, extra=extra)
    return text + receipts.TRAILER + token


def _key_of(partner: sqlite3.Row) -> str:
    """How a partner is named on a forwarding path: its receipt key, or its address if we hold no key."""
    return partner["public_key"] or "address:" + partner["totem_address"]


def _wrap(origin: str, path: list[str], question: str) -> str:
    meta = base64.urlsafe_b64encode(json.dumps({"origin": origin, "path": path}, separators=(",", ":")).encode()).decode()
    return FORWARD_MARK + meta + "\n" + question


def _unwrap(text: str) -> tuple[dict | None, str]:
    """Split a forwarded question into (where it has been, the question). Raises ValueError if the header is unreadable."""
    if not text.startswith(FORWARD_MARK):
        return None, text
    head, _, question = text[len(FORWARD_MARK):].partition("\n")
    meta = json.loads(base64.urlsafe_b64decode(head.strip().encode()))
    if (not isinstance(meta, dict) or not isinstance(meta.get("origin"), str) or not (8 <= len(meta["origin"]) <= 64)
            or not isinstance(meta.get("path"), list) or not meta["path"] or not all(isinstance(k, str) and len(k) <= 300 for k in meta["path"])):
        raise ValueError("bad forwarding header")
    return meta, question.strip()


def _forward(conn: sqlite3.Connection, partner: sqlite3.Row, msg: dict, question: str, meta: dict | None) -> tuple[str, dict] | None:
    """We have nothing on this question. Pass it to a partner we are allowed to pass this asker's questions to."""
    from . import federation

    mine = federation.public_key(conn)
    path = (meta["path"] if meta else [_key_of(partner)]) + [mine]
    if len(path) >= MAX_PATH:
        return None  # we would be the last company allowed on the path; it stops here
    origin = meta["origin"] if meta else hashlib.sha256(f"{mine}:{msg['id']}".encode()).hexdigest()[:32]
    targets = conn.execute("SELECT p.* FROM partner_forwards f JOIN partners p ON p.id = f.to_partner_id "
                           "WHERE f.from_partner_id = ? AND p.enabled = 1 AND p.totem_address != '' ORDER BY p.name", (partner["id"],)).fetchall()
    deadline = time.monotonic() + settings.federation_timeout_s * 0.6  # the asker is waiting on us; leave time to pass the answer back
    for target in targets:
        if target["id"] == partner["id"] or _key_of(target) in path or federation._breaker_open(target["id"]):
            continue  # never back to the asker, never to a company the question has already been through
        out = exchange(conn, target, _wrap(origin, path, question), str(uuid.uuid4()), deadline, nested=True)
        federation._breaker_record(target["id"], out["ok"])
        # Passed on only if they say they found something AND signed for it: we will be answerable for relaying it.
        usable = out["ok"] and out.get("found") is True and out.get("receipt") == "verified"
        audit.log(conn, None, "partner_question_forwarded", from_partner=partner["name"], to_partner=target["name"], origin=origin,
                  ok=out["ok"], used=usable, receipt=out.get("receipt", ""), error=out.get("error", ""))
        if not usable:
            continue
        answer, _ = guardrails.redact(out["answer"][:MAX_REPLY - 600])
        text = (f"{settings.company_name} had nothing on this, so your question was passed to {target['name']}, a partner of ours. "
                "Their answer, unchanged:\n\n" + "\n".join("> " + line for line in answer.splitlines()) +
                f"\n\nThis is {target['name']}'s statement, not {settings.company_name}'s.")
        return text, {"found": True, "origin": origin, "path": path[:-1], "via": out.get("receipt_id", ""), "via_key": _key_of(target)}
    return None


def _answer(conn: sqlite3.Connection, msg: dict) -> str | None:
    """What to say back to one inbound message; None means say nothing."""
    from . import agent, federation  # agent imports federation, which calls into this module

    partner = conn.execute("SELECT * FROM partners WHERE totem_address = ? AND enabled = 1", (msg["sender"],)).fetchone()
    if partner is None:
        audit.log(conn, None, "totem_unknown_sender", sender=msg["sender"][:120], message_id=msg["id"])
        return NOT_SET_UP
    conn.execute("UPDATE totem_inbound SET partner_id = ? WHERE id = ?", (partner["id"], msg["id"]))
    conn.commit()
    replies = conn.execute("SELECT COUNT(*) AS n FROM totem_inbound WHERE conversation_id = ? AND state IN ('answered', 'done')",
                           (msg["conversation"],)).fetchone()["n"]
    if msg["hops"] >= MAX_HOPS or replies >= MAX_REPLIES_PER_CONVERSATION:
        audit.log(conn, None, "totem_loop_paused", partner=partner["name"], message_id=msg["id"], hops=msg["hops"], replies=replies)
        return None
    recent = conn.execute("SELECT COUNT(*) AS n FROM totem_inbound WHERE partner_id = ? AND received_at >= datetime('now', '-1 minute')",
                          (partner["id"],)).fetchone()["n"]
    if recent > settings.federation_inbound_per_minute:
        audit.log(conn, None, "partner_request_rejected", partner=partner["name"], reason="too many requests", via="totem")
        return "Too many messages. Try again in a minute."
    if not msg["text"].strip() or len(msg["text"]) > MAX_TEXT:
        return "That message is empty or too long to handle."
    try:
        meta, text = _unwrap(msg["text"].strip())
    except (ValueError, TypeError):
        return "That forwarded question could not be read."
    text, _ = guardrails.redact(text)
    principal = federation.partner_principal(conn, partner)
    if meta:
        # The sender is asking for someone else. What we shared with the sender is not automatically for its partners.
        def refuse(reason: str, say: str) -> str:
            audit.log(conn, None, "partner_request_rejected", partner=partner["name"], reason=reason, via="totem", origin=meta["origin"])
            return say

        if partner["onward_max_classification"] < 0:
            return refuse("forwarded questions not accepted", "Forwarded questions are not accepted from you. Ask on your own behalf.")
        if (federation.public_key(conn) in meta["path"] or len(meta["path"]) > MAX_PATH - 1
                or (partner["public_key"] and meta["path"][-1] != partner["public_key"])):
            return refuse("forwarding loop or bad path", "That forwarded question was refused: it has been through too many companies, or through this one already.")
        if conn.execute("SELECT 1 FROM totem_inbound WHERE origin = ? AND id != ?", (meta["origin"], msg["id"])).fetchone():
            return refuse("forwarded question seen before", "That forwarded question was already received here by another route.")
        conn.execute("UPDATE totem_inbound SET origin = ? WHERE id = ?", (meta["origin"], msg["id"]))
        conn.commit()
        if _REQUEST.match(text):
            return refuse("forwarded request", "Requests cannot be forwarded. The company that wants this done has to ask directly.")
        principal = dataclasses.replace(principal, clearance=min(principal.clearance, partner["onward_max_classification"]))
    asked = _REQUEST.match(text)
    if asked:
        return _request(conn, partner, msg, asked.group(1), asked.group(2) or "")
    result = agent.run_turn(conn, principal, [], text)
    found = result.confident  # a weak 'closest passages' reply does not count as having the answer
    answer, _ = guardrails.redact(result.answer[:MAX_REPLY])
    titles = [s["title"] for s in result.sources]
    audit.log(conn, None, "partner_question_received", partner=partner["name"], request_id=msg["id"], via="totem", question=text[:500],
              documents_used=result.retrieved_doc_ids, mode=result.mode, forwarded=bool(meta))
    if not found:
        passed_on = _forward(conn, partner, msg, text, meta)
        if passed_on:
            return _signed(conn, partner, msg, "answer", passed_on[0], extra=passed_on[1])
    extra = {"found": found, **({"origin": meta["origin"], "path": meta["path"]} if meta else {})}
    return _signed(conn, partner, msg, "answer", answer + ("\n\nSources: " + "; ".join(titles) if titles else ""), extra=extra)


def _handle(conn: sqlite3.Connection, msg: dict, replies_only: bool = False) -> None:
    if not msg["id"] or not msg["sender"] or msg["sender"] == _me.get("address"):
        return
    # A message in a conversation WE started is the answer to our question (or a follow-up to it).
    # It is recorded and never answered, so two assistants cannot talk each other into a loop.
    if msg["text"].lstrip().startswith(receipts.ACK_PREFIX):
        # A partner's signed acknowledgement of a receipt we issued. Stored; never answered.
        partner = conn.execute("SELECT * FROM partners WHERE totem_address = ? AND enabled = 1", (msg["sender"],)).fetchone()
        if partner is not None:
            receipts.accept_ack(conn, partner, msg["text"])
        _ack(msg["id"])
        return
    ours = conn.execute("SELECT o.id AS out_id, o.reply, o.message_id, o.question_sha256, p.* FROM totem_outbound o JOIN partners p ON p.id = o.partner_id "
                        "WHERE o.conversation_id = ?", (msg["conversation"],)).fetchone() if msg["conversation"] else None
    if ours is not None:
        if msg["sender"] != ours["totem_address"]:
            audit.log(conn, None, "totem_followup", sender=msg["sender"][:120], message_id=msg["id"], text="(not from the partner we asked; ignored)")
            _ack(msg["id"])
            return
        text, token = receipts.split(msg["text"])
        first = ours["reply"] is None
        status, ack, receipt = "none", None, None
        if token:
            # The first message is the answer to our question; later ones (a decision on a request) name no question.
            status, ack, receipt = receipts.accept(conn, ours, token, exchange=ours["message_id"], answer=text,
                                          question_sha256=ours["question_sha256"] if first else None)
        if first:
            found = None if receipt is None or "found" not in receipt else int(bool(receipt["found"]))
            conn.execute("UPDATE totem_outbound SET reply = ?, receipt = ?, receipt_id = ?, found = ? WHERE id = ?",
                         (text[:MAX_REPLY], status, (receipt or {}).get("id", ""), found, ours["out_id"]))
            conn.commit()
        else:
            audit.log(conn, None, "totem_followup", sender=msg["sender"][:120], message_id=msg["id"], receipt=status,
                      text=guardrails.redact(text[:300])[0])
        if ack:
            try:
                _http().post(f"/messages/{msg['id']}/reply", json={"content": {"type": "text", "text": ack}},
                             headers={"Idempotency-Key": f"cb-ack-{msg['id']}"})
            except httpx.HTTPError:
                pass  # they keep an unacknowledged receipt; ours is stored either way
        _ack(msg["id"])
        return
    if replies_only:
        return  # we are in the middle of answering someone and only waiting for a reply; new questions wait their turn
    seen = conn.execute("SELECT state, reply, received_at < datetime('now', '-2 minutes') AS stale FROM totem_inbound WHERE id = ?", (msg["id"],)).fetchone()
    if seen is not None:
        if seen["state"] in ("done", "skipped"):
            _ack(msg["id"])
        elif seen["state"] == "answered":
            _deliver(conn, msg["id"], seen["reply"])  # the work was done; only the sending is repeated
        elif seen["stale"]:
            conn.execute("DELETE FROM totem_inbound WHERE id = ? AND state = 'working'", (msg["id"],))  # a worker died mid-answer
            conn.commit()
        return
    try:
        conn.execute("INSERT INTO totem_inbound (id, conversation_id) VALUES (?, ?)", (msg["id"], msg["conversation"]))
        conn.commit()
    except sqlite3.IntegrityError:
        return  # another process took it
    try:
        reply = _answer(conn, msg)
    except Exception:
        conn.execute("DELETE FROM totem_inbound WHERE id = ?", (msg["id"],))  # not acknowledged, so it will be tried again
        conn.commit()
        raise
    conn.execute("UPDATE totem_inbound SET reply = ?, state = 'answered' WHERE id = ?", (reply, msg["id"]))
    conn.commit()
    _deliver(conn, msg["id"], reply)


def poll_once(conn: sqlite3.Connection, replies_only: bool = False) -> int:
    """Read the inbox once and handle everything waiting. Returns how many messages were looked at."""
    with _lock:
        identity()
        seen, cursor = 0, None
        for _ in range(5):
            r = _http().get("/messages", params={"direction": "inbound", "unread": "true", "limit": 50, **({"cursor": cursor} if cursor else {})})
            r.raise_for_status()
            page = r.json()
            for raw in page.get("data") or []:
                seen += 1
                try:
                    _handle(conn, parse(raw), replies_only)
                except Exception:
                    log.exception("Could not handle a Totem message")
            cursor = page.get("nextCursor")
            if not cursor:
                break
        conn.execute("DELETE FROM totem_inbound WHERE received_at < datetime('now', '-7 days')")
        conn.execute("DELETE FROM totem_outbound WHERE created_at < datetime('now', '-7 days')")
        conn.commit()
        return seen


def start_worker() -> None:
    global _worker
    if not enabled() or settings.totem_poll_seconds <= 0 or _worker is not None:
        return

    def loop() -> None:
        conn, delay = db.connect(), settings.totem_poll_seconds
        while not _stop.is_set():
            try:
                poll_once(conn)
                delay = settings.totem_poll_seconds
            except Exception as exc:  # Totem unreachable: back off, keep going
                log.warning("Totem inbox check failed (%s)", type(exc).__name__)
                delay = min(60.0, delay * 2)
            _stop.wait(delay)
        conn.close()

    _stop.clear()
    _worker = threading.Thread(target=loop, daemon=True, name="totem-inbox")
    _worker.start()


def stop_worker() -> None:
    global _worker
    _stop.set()
    _worker = None


def action_decided(conn: sqlite3.Connection, action: dict) -> None:
    """Tell the partner what happened to a request of theirs. Says only the outcome, nothing internal."""
    row = conn.execute("SELECT id FROM totem_inbound WHERE action_id = ?", (action["id"],)).fetchone()
    if row is None or not enabled():
        return
    text = {"done": "was approved and has been filed", "cancelled": "was declined", "failed": "was approved but could not be completed",
            "expired": "was not approved in time"}.get(action["status"])
    if text is None:
        return
    message = f"Request R{action['id']} {text}."
    partner = conn.execute("SELECT p.* FROM partners p JOIN totem_inbound t ON t.partner_id = p.id WHERE t.id = ?", (row["id"],)).fetchone()
    if partner is not None:
        message += receipts.TRAILER + receipts.issue(conn, partner, "request_decided", row["id"], answer=message, outcome=action["status"],
                                                     reference=f"R{action['id']}")
    try:
        _http().post(f"/messages/{row['id']}/reply", json={"content": {"type": "text", "text": message}},
                     headers={"Idempotency-Key": f"cb-outcome-{action['id']}-{action['status']}"})
    except httpx.HTTPError:
        log.warning("Could not tell the partner the outcome of request %s", action["id"])
    audit.log(conn, None, "totem_request_outcome_sent", action_id=action["id"], outcome=action["status"])


# ---------------------------------------------------------------- sending

def exchange(conn: sqlite3.Connection, partner: sqlite3.Row, question: str, request_id: str, deadline: float, nested: bool = False) -> dict:
    """Send one (already checked and redacted) question to a partner over Totem and wait for the reply."""
    if not enabled():
        return {"ok": False, "error": "Totem is not set up here", "attempts": 0}
    sent, attempts, error = None, 0, "no attempt made"
    while attempts < 3 and time.monotonic() < deadline:
        if attempts:
            time.sleep(min(0.3 * attempts, max(0.0, deadline - time.monotonic())))
        attempts += 1
        try:
            r = _http().post("/messages", json={"to": partner["totem_address"], "content": {"type": "text", "text": question}},
                             headers={"Idempotency-Key": f"cb-q-{request_id}"})
        except httpx.HTTPError as exc:
            error = f"could not reach Totem ({type(exc).__name__})"
            continue
        if r.status_code == 403:
            return {"ok": False, "error": "they have not accepted a connection with us on Totem", "attempts": attempts}
        if r.status_code >= 300:
            error = f"Totem answered with an error ({r.status_code})"
            if r.status_code < 500 and r.status_code != 429:
                break
            continue
        sent = (r.json().get("data") or {})
        break
    conversation = str((sent or {}).get("conversationId") or "")
    if not conversation:
        return {"ok": False, "error": error if sent is None else "Totem did not say which conversation the question is in", "attempts": attempts}
    conn.execute("INSERT INTO totem_outbound (id, partner_id, message_id, conversation_id, question_sha256) VALUES (?, ?, ?, ?, ?)",
                 (request_id, partner["id"], str(sent.get("id") or ""), conversation, receipts.digest(question)))
    conn.commit()
    while time.monotonic() < deadline:
        if _worker is None or nested:  # no background reader, or we ARE the reader (forwarding mid-answer): look ourselves
            try:
                poll_once(conn, replies_only=nested)
            except (httpx.HTTPError, ValueError):
                pass
        got = conn.execute("SELECT reply, receipt, receipt_id, found FROM totem_outbound WHERE id = ?", (request_id,)).fetchone()
        if got["reply"] is not None:
            return {"ok": True, "answer": got["reply"], "attempts": attempts, "receipt": got["receipt"], "receipt_id": got["receipt_id"],
                    "found": None if got["found"] is None else bool(got["found"])}
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    return {"ok": False, "error": "they did not reply in time", "attempts": attempts}
