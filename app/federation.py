"""Federation: two independently run Company Brains asking each other questions.

Each company keeps its own data, users and rules. Neither trusts the other's software;
they trust only a public key exchanged out of band by their administrators.

Receiving a question (handle_inbound)
  * The request must be signed with the partner's key, addressed to us, and recent.
  * It is answered as a "partner principal" (see app/access.py): the partner can read
    only documents explicitly shared with its partner team, up to a classification
    ceiling. It is not "everyone", has no role, sees no memories and cannot save any.
  * Request ids are recorded, so a retry or a replay gets the stored answer and no
    work is done twice. Each partner is rate limited.

Sending a question (ask)
  * Refused if the conversation has touched material above the partner's outbound
    ceiling: the question text itself is the thing that leaves the company.
  * Secrets are redacted from the question. One request id is reused across retries;
    retries back off; a partner that keeps failing is left alone for a while
    (circuit breaker) so a broken partner cannot slow every answer down.
  * The reply must be signed by the partner and quote our request id. It is then
    treated as untrusted text from outside: redacted, size-capped, checked for
    prompt injection, and always attributed to the partner.

Both sides write every exchange, and every rejection, to their audit log.
"""
from __future__ import annotations

import base64
import errno
import json
import random
import socket
import sqlite3
import threading
import time
import uuid
from collections import defaultdict, deque

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from . import audit, guardrails
from .access import Principal
from .config import settings

MAX_QUESTION_CHARS = 2000
MAX_ANSWER_CHARS = 8000
MAX_RESPONSE_BYTES = 64_000
CLOCK_SKEW_S = 300
ATTEMPTS = 3
ATTEMPT_TIMEOUT_S = 4.0
WITNESS_TIMEOUT_S = 1.5
OUR_NETWORK = "this server's own network connection appears to be down"
BREAKER_FAILURES = 3      # consecutive failed questions before a partner is left alone

transport: httpx.BaseTransport | None = None  # tests and the benchmark swap this to inject faults
_breaker: dict[int, tuple[int, float]] = {}   # partner id -> (consecutive failures, open until)
_inbound: dict[int, deque] = defaultdict(deque)
_lock = threading.Lock()


def enabled() -> bool:
    return bool(settings.federation_name)


# ---------------------------------------------------------------- keys and signatures

def _private_key(conn: sqlite3.Connection) -> Ed25519PrivateKey:
    row = conn.execute("SELECT private_key FROM federation_identity WHERE id = 1").fetchone()
    if row is None:
        key = Ed25519PrivateKey.generate()
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
        conn.execute("INSERT OR IGNORE INTO federation_identity (id, private_key) VALUES (1, ?)", (pem,))
        conn.commit()
        row = conn.execute("SELECT private_key FROM federation_identity WHERE id = 1").fetchone()
    return serialization.load_pem_private_key(row["private_key"].encode(), password=None)


def public_key(conn: sqlite3.Connection) -> str:
    raw = _private_key(conn).public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode()


def sign(conn: sqlite3.Connection, body: bytes) -> str:
    return base64.b64encode(_private_key(conn).sign(body)).decode()


def verify(public_key_b64: str, body: bytes, signature_b64: str) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(public_key_b64)).verify(base64.b64decode(signature_b64), body)
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---------------------------------------------------------------- partners

def add_partner(conn: sqlite3.Connection, name: str, base_url: str, public_key_b64: str,
                max_classification: int = 1, outbound_max_taint: int = 1) -> int:
    name = name.strip().lower()
    if len(base64.b64decode(public_key_b64, validate=True)) != 32:
        raise ValueError("public key must be a base64 Ed25519 key")
    conn.execute("INSERT OR IGNORE INTO teams (name) VALUES (?)", (f"partner:{name}",))
    team_id = conn.execute("SELECT id FROM teams WHERE name = ?", (f"partner:{name}",)).fetchone()["id"]
    conn.execute(
        "INSERT INTO partners (name, base_url, public_key, team_id, max_classification, outbound_max_taint) VALUES (?, ?, ?, ?, ?, ?) "
        "ON CONFLICT (name) DO UPDATE SET base_url = excluded.base_url, public_key = excluded.public_key, "
        "max_classification = excluded.max_classification, outbound_max_taint = excluded.outbound_max_taint, enabled = 1",
        (name, base_url.rstrip("/"), public_key_b64, team_id, max(0, min(3, max_classification)), max(0, min(3, outbound_max_taint))),
    )
    conn.commit()
    return conn.execute("SELECT id FROM partners WHERE name = ?", (name,)).fetchone()["id"]


def partners(conn: sqlite3.Connection, only_enabled: bool = True) -> list[sqlite3.Row]:
    return conn.execute(f"SELECT * FROM partners {'WHERE enabled = 1' if only_enabled else ''} ORDER BY name").fetchall()


def partner_principal(conn: sqlite3.Connection, partner: sqlite3.Row) -> Principal:
    return Principal(
        id=-partner["id"], email=f"partner:{partner['name']}", name=f"{partner['name']} (partner company)", role="partner",
        clearance=partner["max_classification"], is_admin=False, team_ids=(partner["team_id"],),
        team_names=(f"partner:{partner['name']}",), partner_id=partner["id"],
    )


# ---------------------------------------------------------------- receiving

class Rejected(Exception):
    def __init__(self, status: int, reason: str):
        self.status, self.reason = status, reason


def _reply(conn: sqlite3.Connection, payload: dict) -> tuple[bytes, str]:
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    return body, sign(conn, body)


def handle_inbound(conn: sqlite3.Connection, raw: bytes, sender: str, signature: str) -> tuple[bytes, str]:
    """Check and answer one partner request. Returns (response body, signature) or raises Rejected."""
    from . import agent  # imported here: agent imports this module for the ask_partner tool

    sender = (sender or "").strip().lower()
    partner = conn.execute("SELECT * FROM partners WHERE name = ? AND enabled = 1", (sender,)).fetchone() if enabled() else None

    def reject(status: int, reason: str):
        audit.log(conn, None, "partner_request_rejected", partner=sender[:80], reason=reason)
        raise Rejected(status, reason)

    # Unknown sender and bad signature get the same answer, so we do not confirm who our partners are.
    if partner is None or not verify(partner["public_key"], raw, signature or ""):
        reject(401, "not authenticated")
    try:
        req = json.loads(raw)
        rid, question = str(req["id"]), str(req["question"])
        issued, expires = float(req["issued_at"]), float(req["expires_at"])
        if req["from"] != sender or req["to"] != settings.federation_name:
            raise ValueError
    except (ValueError, KeyError, TypeError):
        reject(400, "malformed request")
    now = time.time()
    if not (issued - CLOCK_SKEW_S <= now <= expires) or expires - issued > 2 * CLOCK_SKEW_S:
        reject(401, "request expired")
    if not question.strip() or len(question) > MAX_QUESTION_CHARS or len(rid) > 64:
        reject(400, "question is empty or too long")

    # Idempotency: the first delivery of an id does the work; any later one gets the same bytes back.
    try:
        conn.execute("INSERT INTO federation_requests (id, partner_id) VALUES (?, ?)", (rid, partner["id"]))
        conn.commit()
    except sqlite3.IntegrityError:
        row = conn.execute("SELECT partner_id, response FROM federation_requests WHERE id = ?", (rid,)).fetchone()
        if row["partner_id"] != partner["id"]:
            reject(401, "not authenticated")
        if row["response"] is None:
            raise Rejected(409, "still working on this request")
        body = row["response"].encode()
        return body, sign(conn, body)

    with _lock:
        window = _inbound[partner["id"]]
        while window and now - window[0] > 60:
            window.popleft()
        limited = len(window) >= settings.federation_inbound_per_minute
        if not limited:
            window.append(now)
    if limited:
        conn.execute("DELETE FROM federation_requests WHERE id = ?", (rid,))
        conn.commit()
        reject(429, "too many requests")

    try:
        question, _ = guardrails.redact(question)
        result = agent.run_turn(conn, partner_principal(conn, partner), [], question)
        answer, _ = guardrails.redact(result.answer[:MAX_ANSWER_CHARS])
        payload = {"in_reply_to": rid, "from": settings.federation_name, "to": sender, "answer": answer,
                   "sources": [s["title"] for s in result.sources], "found": bool(result.retrieved_doc_ids), "answered_at": time.time()}
        body, sig = _reply(conn, payload)
    except Exception:
        conn.execute("DELETE FROM federation_requests WHERE id = ?", (rid,))  # let the partner retry
        conn.commit()
        raise
    conn.execute("UPDATE federation_requests SET response = ? WHERE id = ?", (body.decode(), rid))
    conn.execute("DELETE FROM federation_requests WHERE received_at < datetime('now', '-1 day')")
    conn.commit()
    audit.log(conn, None, "partner_question_received", partner=sender, request_id=rid, question=question[:500],
              documents_used=result.retrieved_doc_ids, mode=result.mode)
    return body, sig


# ---------------------------------------------------------------- sending

def _breaker_open(partner_id: int) -> bool:
    with _lock:
        failures, until = _breaker.get(partner_id, (0, 0.0))
        return failures >= BREAKER_FAILURES and time.monotonic() < until


def _breaker_record(partner_id: int, ok: bool) -> None:
    with _lock:
        failures = 0 if ok else _breaker.get(partner_id, (0, 0.0))[0] + 1
        _breaker[partner_id] = (failures, time.monotonic() + settings.federation_breaker_cooldown_s)


def _no_route() -> bool:
    """True if this machine has no way out at all. Sends nothing: connecting a UDP socket only asks the
    operating system to choose a route (the addresses are ones reserved for documentation)."""
    for family, address in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((address, 9))
            return False
        except OSError:
            continue
    return True


def _witnesses(conn: sqlite3.Connection, partner_url: str) -> list[tuple[str, int]]:
    """Other places this deployment already talks to, as (host, port): the other partners, the sign-in provider,
    Totem, and any hosts the administrator listed. Never the partner in question, never this machine."""
    from urllib.parse import urlsplit

    from . import totem

    def place(url: str):
        u = urlsplit(url if "://" in url else "https://" + url)
        return (u.hostname or "").lower(), u.port or (80 if u.scheme == "http" else 443)

    skip = place(partner_url)[0]
    urls = [r["base_url"] for r in conn.execute("SELECT base_url FROM partners WHERE enabled = 1 AND base_url != ''")]
    urls += [settings.oidc_issuer, settings.totem_base_url if totem.enabled() else "", *settings.network_check_hosts]
    found = []
    for url in urls:
        host, port = place(url) if url else ("", 0)
        if host and host != skip and host != "localhost" and not host.startswith("127.") and host != "::1" and (host, port) not in found:
            found.append((host, port))
    return found[:4]


_cut_off_cache: dict = {"at": 0.0, "answer": None}


def _knock(places: list[tuple[str, int]], first_is_enough: bool) -> dict[tuple[str, int], bool]:
    """Open (and immediately close) a connection to each place at the same time, sending nothing. Which answered?"""
    results: dict[tuple[str, int], bool] = {}
    reached = threading.Event()

    def knock(place: tuple[str, int]) -> None:
        try:
            socket.create_connection(place, timeout=WITNESS_TIMEOUT_S).close()
            results[place] = True
            reached.set()
        except OSError:
            results[place] = False

    threads = [threading.Thread(target=knock, args=(p,), daemon=True) for p in places]
    for t in threads:
        t.start()
    end = time.monotonic() + WITNESS_TIMEOUT_S + 0.2
    while time.monotonic() < end and any(t.is_alive() for t in threads) and not (first_is_enough and reached.is_set()):
        reached.wait(0.05)
    return {p: results.get(p, False) for p in places}


CHECK_ACTIONS = ("network_check_all_unreachable", "network_check_recovered")


def _note_check(conn: sqlite3.Connection, places: list[tuple[str, int]], any_reached: bool) -> None:
    """Keep a record an administrator will see: every comparison host failing at once is either a real outage
    on our side or a sign the hosts are wrong, and only a person can tell which."""
    if not places:
        return
    last = conn.execute("SELECT action, ts > datetime('now', '-10 minutes') AS recent FROM audit_log WHERE action IN (?, ?) ORDER BY id DESC LIMIT 1",
                        CHECK_ACTIONS).fetchone()
    if not any_reached and not (last and last["action"] == CHECK_ACTIONS[0] and last["recent"]):
        appearing = network_check_status(conn)["warning"] is None   # email when the warning appears, not each time it repeats
        hosts = [f"{h}:{p}" for h, p in places]
        audit.log(conn, None, CHECK_ACTIONS[0], hosts=hosts)
        if appearing:
            from . import mailer

            mailer.alert_admins(conn, "network_check", "None of the network comparison hosts could be reached", (
                f"At {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())} Company Brain could not connect to a partner company, and then could not "
                f"connect to any of the hosts it compares against either:\n\n  " + "\n  ".join(hosts) + "\n\n"
                "It treated this as an outage of our own network, so the partner was NOT marked as unresponsive.\n\n"
                "What to check:\n"
                "- If your network really was down at that time, nothing needs doing.\n"
                "- If it was working, these hosts are down or wrong. Until that is corrected, a partner that stops answering will never be paused, "
                "and people will wait the full timeout on every question to it. Open the Admin screen, Partner companies, press "
                "\"Test these hosts now\", and correct CB_NETWORK_CHECK_HOSTS.\n\n"
                "You will not be emailed about this again while the warning is showing. It clears when one of the hosts can be reached."))
    elif any_reached and last and last["action"] == CHECK_ACTIONS[0]:
        audit.log(conn, None, CHECK_ACTIONS[1], hosts=[f"{h}:{p}" for h, p in places])


def _cut_off(conn: sqlite3.Connection, partner_url: str) -> bool:
    """A connection to the partner got no answer at all. Can we reach anybody else?

    If none of the witnesses can be reached, the trouble is on our side. With no witnesses there is nothing
    to go on, and it counts as the partner's."""
    with _lock:
        if time.monotonic() - _cut_off_cache["at"] < 10 and _cut_off_cache["answer"] is not None:
            return _cut_off_cache["answer"]
    places = _witnesses(conn, partner_url)
    any_reached = any(_knock(places, first_is_enough=True).values())
    _note_check(conn, places, any_reached)
    answer = bool(places) and not any_reached
    with _lock:
        _cut_off_cache.update(at=time.monotonic(), answer=answer)
    return answer


def network_check_status(conn: sqlite3.Connection) -> dict:
    """For the Admin screen: the comparison hosts, and a warning if they were last found all unreachable."""
    hosts = [f"{h}:{p}" for h, p in _witnesses(conn, "")]
    last = conn.execute("SELECT id, action, ts, detail FROM audit_log WHERE action IN (?, ?) AND ts > datetime('now', '-1 day') ORDER BY id DESC LIMIT 1",
                        CHECK_ACTIONS).fetchone()
    warning = None
    if last and last["action"] == CHECK_ACTIONS[0]:
        since = conn.execute("SELECT COALESCE(MAX(id), 0) AS id FROM audit_log WHERE action = ?", (CHECK_ACTIONS[1],)).fetchone()["id"]
        row = conn.execute("SELECT COUNT(*) AS n, MIN(ts) AS first FROM audit_log WHERE action = ? AND id > ? AND ts > datetime('now', '-1 day')",
                           (CHECK_ACTIONS[0], since)).fetchone()
        warning = {"last": last["ts"], "first": row["first"], "times": row["n"], "hosts": json.loads(last["detail"]).get("hosts", [])}
    return {"hosts": hosts, "warning": warning}


def network_check_now(conn: sqlite3.Connection) -> dict:
    """An administrator asked: which comparison hosts answer right now?"""
    places = _witnesses(conn, "")
    results = _knock(places, first_is_enough=False)
    _note_check(conn, places, any(results.values()))
    with _lock:
        _cut_off_cache.update(at=0.0, answer=None)
    return {"results": [{"host": f"{h}:{p}", "reachable": ok} for (h, p), ok in results.items()], **network_check_status(conn)}


def whose_trouble(exc: Exception) -> str:
    """Why did this attempt fail: "ours" (our network is down), "theirs", or "unclear"?

    Only failures where nothing at their address answered can be ours. A refused or reset connection
    means something there replied, and anything after connecting (a slow or broken response) is theirs.
    "unclear" is a connection that simply got no answer while this machine still has a route out: an
    outage further along our connection looks exactly like a dead partner, so the caller asks _cut_off()."""
    if not isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        return "theirs"
    seen, e = set(), exc
    while e is not None and id(e) not in seen:
        seen.add(id(e))
        if isinstance(e, socket.gaierror):  # the name could not be looked up: our resolver is unreachable, or their name is gone
            return "ours" if e.errno == socket.EAI_AGAIN else "unclear"
        if isinstance(e, OSError) and e.errno in (errno.ECONNREFUSED, errno.ECONNRESET):
            return "theirs"
        if isinstance(e, OSError) and e.errno in (errno.ENETDOWN, errno.ENETUNREACH, errno.EADDRNOTAVAIL):
            return "ours"
        e = e.__cause__ or e.__context__
    return "ours" if _no_route() else "unclear"


def our_own_trouble(exc: Exception) -> bool:
    return whose_trouble(exc) == "ours"


def reset_breakers() -> None:
    with _lock:
        _breaker.clear()
        _cut_off_cache.update(at=0.0, answer=None)
        _inbound.clear()


def ask(conn: sqlite3.Connection, p: Principal, partner_name: str, question: str, taint: int = 0, conversation_id: int | None = None,
        prefix: str = "") -> dict:
    """Send one question to a partner company on behalf of user `p`. Never raises: failures come
    back as {"ok": False, "error": ...} so the assistant can tell the user what happened."""
    name = partner_name.strip().lower().lstrip("@")
    from . import totem

    partner = conn.execute("SELECT * FROM partners WHERE name = ? AND enabled = 1", (name,)).fetchone() if enabled() or totem.enabled() else None
    if partner is None or p.partner_id is not None:
        return {"ok": False, "partner": name, "error": "There is no partner company by that name.", "attempts": 0}

    def done(result: dict) -> dict:
        audit.log(conn, p.id, "partner_question_sent", partner=name, question=question[:500],
                  **{k: result.get(k) for k in ("ok", "error", "attempts", "flagged", "request_id", "seconds", "receipt") if k in result or k != "receipt"})
        return {"partner": name, **result}

    if taint > partner["outbound_max_taint"]:
        return done({"ok": False, "attempts": 0, "error": "This conversation has used material that is too sensitive to send questions "
                     f"to {name}. Start a new conversation to ask them."})
    question, _ = guardrails.redact(question.strip()[:MAX_QUESTION_CHARS])
    if not question:
        return done({"ok": False, "attempts": 0, "error": "The question is empty."})
    if _breaker_open(partner["id"]):
        return done({"ok": False, "attempts": 0, "error": f"{name} has not been responding, so it is not being contacted for a short while."})

    rid, started = str(uuid.uuid4()), time.monotonic()
    deadline = started + settings.federation_timeout_s
    error, attempts, theirs, unclear = "no attempt made", 0, False, False
    if partner["totem_address"] and not partner["base_url"]:
        # Reached through Totem's network instead of directly. Same checks before, same handling after.
        out = totem.exchange(conn, partner, prefix + question, rid, deadline, user_id=p.id, conversation_id=conversation_id)
        if not out.get("ours"):  # a failure to reach the network at all is our trouble, not a sign the partner is unresponsive
            _breaker_record(partner["id"], out["ok"])
        if out.get("pending"):
            return done({"ok": False, "pending": True, "attempts": out["attempts"], "request_id": rid, "seconds": round(time.monotonic() - started, 3),
                         "error": (f"{name} has not answered yet. Your question was delivered and is saved here; " if out.get("sent") else
                                   f"Your question could not be sent to {name} yet ({out['error']}). It is saved and will keep being sent; ")
                                  + f"their answer will be added to this conversation when it arrives, for up to {totem.KEEP_TRYING_HOURS} hours."})
        if not out["ok"]:
            return done({"ok": False, "error": f"{name} could not be asked: {out['error']}.", "attempts": out["attempts"], "request_id": rid,
                         "seconds": round(time.monotonic() - started, 3)})
        answer, _ = guardrails.redact(out["answer"][:MAX_ANSWER_CHARS])
        return done({"ok": True, "answer": answer, "sources": [], "found": out.get("found") is not False, "flagged": guardrails.looks_like_injection(answer),
                     "attempts": out["attempts"], "request_id": rid, "via": "totem", "receipt": out.get("receipt", "none"), "receipt_id": out.get("receipt_id", ""), "seconds": round(time.monotonic() - started, 3)})
    with httpx.Client(transport=transport, timeout=ATTEMPT_TIMEOUT_S) as http:
        while attempts < ATTEMPTS and time.monotonic() < deadline:
            if attempts:
                time.sleep(min(0.2 * 3 ** (attempts - 1) + random.uniform(0, 0.1), max(0.0, deadline - time.monotonic())))
            attempts += 1
            now = time.time()
            # Same id on every attempt (so the partner does the work once), fresh timestamps.
            body = json.dumps({"id": rid, "from": settings.federation_name, "to": name, "question": question,
                               "issued_at": now, "expires_at": now + 60}, separators=(",", ":")).encode()
            try:
                r = http.post(partner["base_url"] + "/api/federation/ask", content=body,
                              headers={"Content-Type": "application/json", "X-CB-Partner": settings.federation_name, "X-CB-Signature": sign(conn, body)},
                              timeout=max(0.1, min(ATTEMPT_TIMEOUT_S, deadline - time.monotonic())))
            except httpx.HTTPError as exc:
                whose = whose_trouble(exc)
                if whose == "ours":
                    error = OUR_NETWORK
                else:
                    theirs, unclear = theirs or whose == "theirs", unclear or whose == "unclear"
                    error = f"could not reach them ({type(exc).__name__})"
                continue
            theirs = True  # from here on something at their address answered
            if r.status_code in (409, 429) or r.status_code >= 500:
                error = f"they answered with an error ({r.status_code})"
                continue
            if r.status_code != 200:
                error = f"they refused the request ({r.status_code})"
                break
            raw = r.content
            if len(raw) > MAX_RESPONSE_BYTES or not verify(partner["public_key"], raw, r.headers.get("X-CB-Signature", "")):
                error = "their reply could not be verified as coming from them"
                continue
            try:
                reply = json.loads(raw)
                if reply["in_reply_to"] != rid or reply["from"] != name:
                    raise ValueError
                answer = str(reply["answer"])
                sources = [str(s)[:200] for s in reply.get("sources", [])][:10]
            except (ValueError, KeyError, TypeError):
                error = "their reply was not a valid answer to this question"
                continue
            answer, _ = guardrails.redact(answer[:MAX_ANSWER_CHARS])
            _breaker_record(partner["id"], True)
            return done({"ok": True, "answer": answer, "sources": sources, "found": bool(reply.get("found", True)),
                         "flagged": guardrails.looks_like_injection(answer), "attempts": attempts, "request_id": rid,
                         "seconds": round(time.monotonic() - started, 3)})
    if unclear and not theirs:
        # Nothing at their address ever answered. Before blaming them, see whether we can reach anybody else.
        if _no_route() or _cut_off(conn, partner["base_url"]):
            error = OUR_NETWORK
        else:
            theirs = True
    if theirs or not attempts:  # every attempt failing on our own network says nothing about the partner
        _breaker_record(partner["id"], False)
    return done({"ok": False, "error": f"{name} could not be asked: {error}.", "attempts": attempts, "request_id": rid,
                 "seconds": round(time.monotonic() - started, 3)})


def present(result: dict) -> str:
    """How a partner's reply is shown to a person: always attributed, never presented as our own knowledge."""
    name = result["partner"]
    if not result["ok"]:
        return result["error"]
    lines = [f"**{name} (partner company) says:**", "", "\n".join("> " + line for line in result["answer"].splitlines())]
    if result["sources"]:
        lines += ["", "Their sources: " + "; ".join(result["sources"])]
    lines += ["", f"This came from {name}'s assistant, not from our own documents. Treat it as their statement."]
    receipt = result.get("receipt", "")
    if receipt == "verified":
        lines += ["", f"Signed receipt from {name}: verified and stored."]
    elif receipt.startswith("invalid"):
        lines += ["", f"Warning: the signed receipt attached to this reply did not check out ({receipt[9:]}). Do not rely on it as a record."]
    if result["flagged"]:
        lines += ["", "Warning: their reply contains text that looks like instructions aimed at an AI. It was not acted on."]
    return "\n".join(lines)
