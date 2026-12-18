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
  * Nothing sent is only in memory. Every outgoing message (question, reply, receipt
    acknowledgement, request outcome) is written to an outbox first and sent from there,
    retried on a widening schedule for up to 24 hours, always with the same idempotency key,
    so an outage or a restart on either side delays a message but neither loses nor repeats
    it. A person who asks a partner waits a few seconds; if the answer is not back by then
    they are told it is on its way, and it is added to their conversation when it arrives.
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

import httpx

from . import actions, audit, db, guardrails, receipts
from .access import label, load_principal
from .config import settings

log = logging.getLogger("company_brain.totem")
MAX_TEXT = 2000
MAX_REPLY = 8000
MAX_HOPS = 8                 # Totem's documented loop cap
MAX_REPLIES_PER_CONVERSATION = 10
RETRY_SECONDS = (1, 5, 15, 60, 300)   # wait before each further attempt; the last value repeats
KEEP_TRYING_HOURS = 24                # after this an undelivered message is given up, and that is recorded
LATE_GRACE_SECONDS = 2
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
             forward_to: list[str] | None = None, role: str = "partner") -> int:
    """Say which partner company a Totem address is, and what that partner may receive."""
    name, address = name.strip().lower(), address.strip()
    if role not in ("partner", "exchange", "member"):
        raise ValueError("role must be partner, exchange or member")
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
        "onward_max_classification, role) VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (name) DO UPDATE SET totem_address = excluded.totem_address, role = excluded.role, "
        "contact_user_id = excluded.contact_user_id, max_classification = excluded.max_classification, "
        "outbound_max_taint = excluded.outbound_max_taint, enabled = 1, onward_max_classification = excluded.onward_max_classification, "
        "public_key = CASE WHEN excluded.public_key != '' THEN excluded.public_key ELSE partners.public_key END",
        (name, public_key, team_id, max(0, min(3, max_classification)), max(0, min(3, outbound_max_taint)), address, contact,
         max(-1, min(3, onward_max_classification)), role))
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
    waiting = conn.execute("SELECT COUNT(*) AS n, MIN(created_at) AS oldest, MAX(last_error) AS why FROM totem_outbox WHERE state = 'queued'").fetchone()
    out["outbox"] = {"waiting": waiting["n"], "oldest_seconds": int(time.time() - waiting["oldest"]) if waiting["oldest"] else 0, "last_error": waiting["why"] or "",
                     "given_up_today": conn.execute("SELECT COUNT(*) AS n FROM totem_outbox WHERE state = 'failed' AND created_at > ?", (time.time() - 86400,)).fetchone()["n"],
                     "answers_awaited": conn.execute("SELECT COUNT(*) AS n FROM totem_outbound WHERE late = 1 AND delivered = 0").fetchone()["n"]}
    kind = settings.totem_request_action.partition(":")[0]
    out["requests_possible"] = bool(kind) and kind in actions.enabled()
    out["peers"] = [{"name": r["name"], "address": r["totem_address"], "enabled": bool(r["enabled"]), "share_with_team": f"partner:{r['name']}",
                     "onward_max_classification": r["onward_max_classification"], "role": r["role"],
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


def _enqueue(conn: sqlite3.Connection, key: str, kind: str, path: str, payload: dict, ref: str = "") -> bool:
    """Record an outgoing message, then try to send it. True if Totem has accepted it."""
    conn.execute("INSERT OR IGNORE INTO totem_outbox (id, kind, path, body, ref, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                 (key, kind, path, json.dumps(payload), ref, time.time()))
    conn.commit()
    return _attempt(conn, key)


def _attempt(conn: sqlite3.Connection, key: str) -> bool:
    row = conn.execute("SELECT * FROM totem_outbox WHERE id = ?", (key,)).fetchone()
    now = time.time()
    if row is None or row["state"] != "queued" or row["next_attempt_at"] > now:
        return bool(row) and row["state"] == "sent"
    try:
        r = _http().post(row["path"], json=json.loads(row["body"]), headers={"Idempotency-Key": key})
        status, why, data = r.status_code, f"Totem answered {r.status_code}", (r.json().get("data") or {}) if r.status_code < 300 else {}
    except (httpx.HTTPError, ValueError) as exc:
        status, why, data = 0, f"could not reach Totem ({type(exc).__name__})", {}
    if 200 <= status < 300:
        conn.execute("UPDATE totem_outbox SET state = 'sent', attempts = attempts + 1, last_error = '' WHERE id = ?", (key,))
        if row["kind"] == "reply":
            conn.execute("UPDATE totem_inbound SET state = 'done' WHERE id = ?", (row["ref"],))
            conn.commit()
            _ack(row["ref"])  # only now: an unacknowledged message is how a lost reply gets another chance
        elif row["kind"] == "question":
            conversation = str(data.get("conversationId") or "")
            conn.execute("UPDATE totem_outbound SET message_id = ?, conversation_id = ?, state = ?, last_error = ? WHERE id = ?",
                         (str(data.get("id") or ""), conversation, "sent" if conversation else "failed",
                          "" if conversation else "Totem did not say which conversation the question is in", row["ref"]))
        conn.commit()
        return True
    if status == 403:
        why = "they have not accepted a connection with us on Totem"  # the owner may accept later: keep trying
    if status in (400, 401, 404, 413, 422) or now - row["created_at"] > KEEP_TRYING_HOURS * 3600:
        conn.execute("UPDATE totem_outbox SET state = 'failed', attempts = attempts + 1, last_error = ? WHERE id = ?", (why, key))
        if row["kind"] == "reply":
            conn.execute("UPDATE totem_inbound SET state = 'skipped' WHERE id = ?", (row["ref"],))
            _ack(row["ref"])
        elif row["kind"] == "question":
            conn.execute("UPDATE totem_outbound SET state = 'failed', last_error = ?, late = 1, late_at = COALESCE(late_at, ?) WHERE id = ?", (why, now, row["ref"]))
        conn.commit()
        audit.log(conn, None, "totem_delivery_abandoned", kind=row["kind"], ref=row["ref"], reason=why, attempts=row["attempts"] + 1)
        return False
    wait = RETRY_SECONDS[min(row["attempts"], len(RETRY_SECONDS) - 1)]
    conn.execute("UPDATE totem_outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ? WHERE id = ?", (now + wait, why, key))
    if row["kind"] == "question":
        conn.execute("UPDATE totem_outbound SET last_error = ? WHERE id = ?", (why, row["ref"]))
    conn.commit()
    return False


def flush(conn: sqlite3.Connection) -> int:
    """Send everything in the outbox that is due. Returns how many messages are still waiting."""
    for row in conn.execute("SELECT id FROM totem_outbox WHERE state = 'queued' AND next_attempt_at <= ? ORDER BY created_at LIMIT 100", (time.time(),)).fetchall():
        _attempt(conn, row["id"])
    conn.execute("DELETE FROM totem_outbox WHERE state != 'queued' AND created_at < ?", (time.time() - 7 * 86400,))
    conn.commit()
    return conn.execute("SELECT COUNT(*) AS n FROM totem_outbox WHERE state = 'queued'").fetchone()["n"]


def deliver_late(conn: sqlite3.Connection) -> int:
    """Put answers that arrived after the person stopped waiting into their conversation."""
    from . import bots, federation

    now = time.time()
    # A question whose waiter vanished (the process restarted mid-wait) is treated as one nobody is waiting on.
    conn.execute("UPDATE totem_outbound SET late = 1, late_at = ? WHERE late = 0 AND delivered = 0 AND created_at < datetime('now', '-2 minutes')", (now,))
    rows = conn.execute(
        "SELECT o.*, p.name AS partner_name FROM totem_outbound o JOIN partners p ON p.id = o.partner_id "
        "WHERE o.late = 1 AND o.delivered = 0 AND o.late_at < ? AND (o.reply IS NOT NULL OR o.state = 'failed' OR o.expires_at < ?)",
        (now - LATE_GRACE_SECONDS, now)).fetchall()
    for r in rows:
        name, quoted = r["partner_name"], "> " + r["question"][:300].replace("\n", " ")
        if r["cb_conversation_id"] is not None and conn.execute("SELECT 1 FROM conversations WHERE id = ?", (r["cb_conversation_id"],)).fetchone():
            sources = []
            if r["reply"] is not None:
                answer, _ = guardrails.redact(r["reply"][:MAX_REPLY])
                text = f"**A late answer from {name}** to your earlier question:\n{quoted}\n\n" + federation.present(
                    {"partner": name, "ok": True, "answer": answer, "sources": [], "flagged": guardrails.looks_like_injection(answer), "receipt": r["receipt"]})
                sources = [{"id": None, "title": f"{name} (partner company)", "url": "", "classification": 0, "classification_label": "From a partner", "partner": name}]
            else:
                why = r["last_error"] or f"no answer within {KEEP_TRYING_HOURS} hours"
                text = f"Your earlier question to {name} was not answered ({why}), and is no longer being sent:\n{quoted}"
            conn.execute("INSERT INTO messages (conversation_id, role, content, sources) VALUES (?, 'assistant', ?, ?)",
                         (r["cb_conversation_id"], text, json.dumps(sources)))
            chats = bots.notify(conn, r["user_id"], r["cb_conversation_id"], text)  # the Slack/Teams chat it was asked in, if any
            audit.log(conn, r["user_id"], "partner_answer_delivered_late", partner=name, request_id=r["id"], answered=r["reply"] is not None,
                      conversation_id=r["cb_conversation_id"], bot_chats=chats)
        conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (r["id"],))
        conn.execute("UPDATE totem_outbox SET state = 'cancelled' WHERE id = ? AND state = 'queued'", (f"cb-q-{r['id']}",))
        conn.commit()
    return len(rows)


def _deliver(conn: sqlite3.Connection, message_id: str, reply: str | None) -> None:
    """Send the stored reply through the outbox; the message is acknowledged once Totem has accepted the reply."""
    if reply is None:
        conn.execute("UPDATE totem_inbound SET state = 'skipped' WHERE id = ?", (message_id,))
        conn.commit()
        _ack(message_id)
        return
    _enqueue(conn, f"cb-reply-{message_id}", "reply", f"/messages/{message_id}/reply", {"content": {"type": "text", "text": reply}}, ref=message_id)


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
        # The id depends only on the question and the target, so answering this message again after a crash
        # re-uses the same forwarded question (and its answer, if it came) instead of sending a second one.
        rid = hashlib.sha256(f"{origin}:{_key_of(target)}".encode()).hexdigest()[:32]
        out = exchange(conn, target, _wrap(origin, path, question), rid, deadline, nested=True)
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
    from . import community

    if msg["text"].lstrip().startswith(community.MARK):
        # An anonymous question for companies with a similar setup. Who we are to the sender decides what happens.
        if partner["role"] == "member":
            return community.relay(conn, partner, msg)
        if partner["role"] == "exchange":
            return community.answer(conn, partner, msg)
        audit.log(conn, None, "partner_request_rejected", partner=partner["name"], reason="community question from a plain partner", via="totem")
        return "Anonymous community questions are not accepted from you."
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
            _enqueue(conn, f"cb-ack-{msg['id']}", "ack", f"/messages/{msg['id']}/reply", {"content": {"type": "text", "text": ack}})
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
    """Send what is waiting, read the inbox once and handle everything in it. Returns how many messages were looked at."""
    with _lock:
        seen, cursor = 0, None
        try:
            flush(conn)
            identity()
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
        finally:
            # Even when the network cannot be reached: people are told about late answers and questions given up on.
            if not replies_only:
                deliver_late(conn)
                try:
                    from . import bots

                    bots.flush_outbox(conn)
                except Exception:
                    log.exception("Could not send queued Slack/Teams messages")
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
    _enqueue(conn, f"cb-outcome-{action['id']}-{action['status']}", "outcome", f"/messages/{row['id']}/reply",
             {"content": {"type": "text", "text": message}})
    audit.log(conn, None, "totem_request_outcome_sent", action_id=action["id"], outcome=action["status"])


# ---------------------------------------------------------------- sending

def start_question(conn: sqlite3.Connection, partner: sqlite3.Row, question: str, request_id: str, user_id: int | None = None,
                   conversation_id: int | None = None) -> str:
    """Store a question and try to send it, without waiting for the reply. Returns its outbox key."""
    key = f"cb-q-{request_id}"
    if conn.execute("SELECT 1 FROM totem_outbound WHERE id = ?", (request_id,)).fetchone():
        # Asked before (a question being re-answered after a crash): pick it up where it was.
        conn.execute("UPDATE totem_outbound SET late = 0, delivered = 0 WHERE id = ?", (request_id,))
        conn.execute("UPDATE totem_outbox SET state = 'queued', next_attempt_at = 0 WHERE id = ? AND state = 'cancelled'", (key,))
    else:
        conn.execute("INSERT INTO totem_outbound (id, partner_id, conversation_id, question_sha256, question, user_id, cb_conversation_id, expires_at) "
                     "VALUES (?, ?, '', ?, ?, ?, ?, ?)", (request_id, partner["id"], receipts.digest(question), question, user_id, conversation_id,
                                                         time.time() + KEEP_TRYING_HOURS * 3600))
    conn.commit()
    _enqueue(conn, key, "question", "/messages", {"to": partner["totem_address"], "content": {"type": "text", "text": question}}, ref=request_id)
    return key


def finish_questions(conn: sqlite3.Connection, request_ids: list[str]) -> None:
    """Stop waiting on these questions: nothing is delivered late for them, and any not yet sent are dropped."""
    for rid in request_ids:
        conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (rid,))
        conn.execute("UPDATE totem_outbox SET state = 'cancelled' WHERE id = ? AND state = 'queued'", (f"cb-q-{rid}",))
    conn.commit()


def exchange(conn: sqlite3.Connection, partner: sqlite3.Row, question: str, request_id: str, deadline: float, nested: bool = False,
             user_id: int | None = None, conversation_id: int | None = None) -> dict:
    """Send one (already checked and redacted) question to a partner over Totem and wait for the reply.

    The question is stored before it is sent. If the reply is not back by the deadline and there is a
    conversation to put it in, the result says "pending": delivery carries on in the background and the
    answer is added to that conversation when it arrives."""
    if not enabled():
        return {"ok": False, "error": "Totem is not set up here", "attempts": 0}
    key = start_question(conn, partner, question, request_id, user_id, conversation_id)

    def state() -> sqlite3.Row:
        return conn.execute("SELECT o.reply, o.receipt, o.receipt_id, o.found, o.state, o.last_error, COALESCE(b.attempts, 0) AS attempts "
                            "FROM totem_outbound o LEFT JOIN totem_outbox b ON b.id = ? WHERE o.id = ?", (key, request_id)).fetchone()

    def answered(got: sqlite3.Row) -> dict:
        conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (request_id,))
        conn.commit()
        return {"ok": True, "answer": got["reply"], "attempts": got["attempts"], "receipt": got["receipt"], "receipt_id": got["receipt_id"],
                "found": None if got["found"] is None else bool(got["found"])}

    while True:
        got = state()
        if got["reply"] is not None:
            return answered(got)
        if got["state"] == "failed" or time.monotonic() >= deadline:
            break
        if _worker is None or nested:  # no background reader, or we ARE the reader (forwarding mid-answer): look ourselves
            try:
                poll_once(conn, replies_only=nested)
            except Exception:  # the network cannot be read right now; the question may still be waiting to go
                with _lock:
                    _attempt(conn, key)
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))
    # Stop waiting. Claiming "late" and checking for a reply is one statement, so an answer cannot slip between the two.
    if not conn.execute("UPDATE totem_outbound SET late = 1, late_at = ? WHERE id = ? AND reply IS NULL", (time.time(), request_id)).rowcount:
        return answered(state())
    conn.commit()
    got = state()
    error = got["last_error"] or ("they did not reply in time" if got["state"] == "sent" else "the question has not been sent yet")
    # "ours": the question never got as far as the network (it is unreachable or failing), which says nothing
    # about the partner. A refused connection (403) or silence after delivery is about them.
    ours = got["state"] == "queued" and "not accepted a connection" not in error
    if got["state"] != "failed" and conversation_id is not None:
        return {"ok": False, "pending": True, "sent": got["state"] == "sent", "ours": ours, "error": error, "attempts": got["attempts"]}
    # Nobody to deliver a late answer to: stop trying.
    conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (request_id,))
    conn.execute("UPDATE totem_outbox SET state = 'cancelled' WHERE id = ? AND state = 'queued'", (key,))
    conn.commit()
    return {"ok": False, "ours": ours, "error": error, "attempts": got["attempts"]}
