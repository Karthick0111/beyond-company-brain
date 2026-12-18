"""Anonymous help from companies with a similar setup.

The problem: someone's Mac will not connect to the VPN and nothing in our own documents
helps. Another company running the same device management and the same VPN client has
probably solved it. But a list of which security and infrastructure products a company
runs is exactly what an attacker wants, so nobody should have to publish one to get help.

How it works here
  * Each company's assistant builds a SETUP PROFILE of its own company from the documents
    it already indexes (which device management, sign-in, VPN, compliance regimes, ...).
    The profile NEVER LEAVES the company. An administrator can switch any fact off.
  * Companies do not talk to each other. Each is connected only to a neutral RELAY (another
    agent on the network, run by someone they all trust). A question goes to the relay with
    just the few setup facts that matter for THAT question ("macOS, Jamf, GlobalProtect"),
    and the relay passes it to the other members as its own question.
  * Each member decides LOCALLY whether its setup is similar enough, by comparing those
    facts with its own profile. If not, it says so and searches nothing. If so, it answers
    only from documents its administrator shared with the relay.
  * Names are removed on the way out, at both ends: company name, people, email addresses,
    domains, links, internal host names. The asker gets "a company with a similar setup
    says ...". Neither company learns who the other is, or its network address or key.
  * The relay refuses to pass a question on unless there are enough other members that the
    answer could have come from more than one of them.

What this does not hide (see README): the relay operator knows who asked and who answered;
text can still give a company away by what it describes; and with few members the set of
possible answerers is small.
"""
from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import random
import re
import sqlite3
import time
from urllib.parse import urlsplit

from . import audit, guardrails
from .access import Principal
from .config import settings

MARK = "[community-question v1] "
OUTCOME_MARK = "[community-outcome v1] "      # a member tells the relay whether the answer it was given worked
ADVISORY_MARK = "[community-advisory v1] "    # the relay warns members that several of them have the same problem
MARKS = (MARK, OUTCOME_MARK, ADVISORY_MARK)
MIN_DOCUMENTS = 2        # a product counts as "we use this" once this many documents mention it
MAX_FANOUT = 8
NOT_SIMILAR = "Not a similar setup."
NOBODY = "No company with a similar setup had an answer."

# Product names per kind of system. Patterns are matched as whole words, ignoring case.
CATALOGUE: dict[str, dict[str, list[str]]] = {
    "os": {"macos": [r"mac ?os", r"macbooks?", r"macs?"], "windows": [r"windows"], "linux": [r"ubuntu", r"linux"]},
    "mdm": {"jamf": [r"jamf"], "intune": [r"intune"], "kandji": [r"kandji"], "mosyle": [r"mosyle"], "workspace one": [r"workspace one", r"airwatch"]},
    "idp": {"okta": [r"okta"], "entra id": [r"entra", r"azure ad", r"azure active directory"], "google workspace": [r"google workspace"],
            "onelogin": [r"onelogin"], "ping identity": [r"pingone", r"pingfederate"], "duo": [r"duo"]},
    "vpn": {"globalprotect": [r"global ?protect"], "anyconnect": [r"any ?connect"], "zscaler": [r"zscaler"], "tailscale": [r"tailscale"],
            "wireguard": [r"wireguard"], "openvpn": [r"openvpn"], "forticlient": [r"forticlient", r"fortinet"]},
    "edr": {"crowdstrike": [r"crowdstrike", r"falcon sensor"], "sentinelone": [r"sentinelone", r"sentinel one"],
            "defender": [r"defender for endpoint", r"microsoft defender"], "sophos": [r"sophos"]},
    "email": {"microsoft 365": [r"microsoft 365", r"office 365", r"outlook", r"exchange online"], "gmail": [r"gmail"]},
    "itsm": {"servicenow": [r"service ?now"], "jira service management": [r"jira service"], "zendesk": [r"zendesk"], "freshservice": [r"freshservice"]},
    "network": {"meraki": [r"meraki"], "unifi": [r"unifi", r"ubiquiti"], "aruba": [r"aruba"]},
    "encryption": {"filevault": [r"filevault"], "bitlocker": [r"bitlocker"]},
    "compliance": {"soc 2": [r"soc ?2"], "iso 27001": [r"iso ?27001"], "hipaa": [r"hipaa"], "pci dss": [r"pci[ -]dss"], "gdpr": [r"gdpr"], "fedramp": [r"fedramp"]},
    "cloud": {"aws": [r"aws", r"amazon web services"], "azure": [r"azure"], "gcp": [r"google cloud", r"gcp"]},
}
LABELS = {"os": "operating system", "mdm": "device management", "idp": "sign-in", "vpn": "VPN", "edr": "endpoint security", "email": "email",
          "itsm": "service desk", "network": "network", "encryption": "disk encryption", "compliance": "compliance", "cloud": "cloud"}
# Words that show what a question is about, when it names no product.
TOPICS = {
    "os": r"mac|macbook|macos|laptop|windows|pc", "vpn": r"vpn|remote access", "idp": r"sso|single sign|log ?in|sign ?in|password|mfa|2fa|locked out",
    "mdm": r"enrol\w*|managed device|self service|configuration profile|device management", "email": r"e-?mail|mailbox|calendar invite",
    "network": r"wi-?fi|wireless|ethernet|network", "edr": r"antivirus|malware|quarantin\w*|endpoint protection",
    "encryption": r"disk encryption|recovery key|encrypt\w*",
}
RELATED = {"os": ("mdm",)}  # a question about a Mac is also about how Macs are managed here


def _rx(patterns: list[str]) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(patterns) + r")(?![A-Za-z0-9])", re.I)


_PRODUCT = {(cat, product): _rx(pats) for cat, products in CATALOGUE.items() for product, pats in products.items()}
_TOPIC = {cat: _rx([pat]) for cat, pat in TOPICS.items()}


def named_in(text: str) -> dict[str, set[str]]:
    """Products the text names, by kind of system."""
    out: dict[str, set[str]] = {}
    for (cat, product), rx in _PRODUCT.items():
        if rx.search(text):
            out.setdefault(cat, set()).add(product)
    return out


# ---------------------------------------------------------------- this company's setup profile (never sent anywhere)

_derived_at = 0.0


def derive(conn: sqlite3.Connection) -> int:
    """Rebuild the profile from every indexed document: how many documents mention each product.

    Reads all documents whatever their classification, and keeps only product names and counts.
    A fact an administrator switched off stays off; facts added by hand are kept."""
    global _derived_at
    counts: dict[tuple[str, str], int] = {}
    for row in conn.execute("SELECT title, body FROM documents"):
        for cat, products in named_in(row["title"] + "\n" + row["body"]).items():
            for product in products:
                counts[(cat, product)] = counts.get((cat, product), 0) + 1
    conn.execute("UPDATE setup_profile SET documents = 0")
    for (cat, product), n in counts.items():
        conn.execute("INSERT INTO setup_profile (category, product, documents) VALUES (?, ?, ?) "
                     "ON CONFLICT (category, product) DO UPDATE SET documents = excluded.documents", (cat, product, n))
    conn.execute("DELETE FROM setup_profile WHERE documents = 0 AND manual = 0 AND enabled = 1")
    conn.commit()
    _derived_at = time.monotonic()
    return len(counts)


def facts(conn: sqlite3.Connection) -> list[dict]:
    if time.monotonic() - _derived_at > 3600 or not _derived_at:
        derive(conn)
    return [{"category": r["category"], "label": LABELS.get(r["category"], r["category"]), "product": r["product"], "documents": r["documents"],
             "enabled": bool(r["enabled"]), "manual": bool(r["manual"]), "used": bool(r["enabled"]) and (r["documents"] >= MIN_DOCUMENTS or bool(r["manual"]))}
            for r in conn.execute("SELECT * FROM setup_profile ORDER BY category, product")]


def own(conn: sqlite3.Connection) -> dict[str, set[str]]:
    """What this company runs, by kind of system: only facts that are switched on and well enough supported."""
    out: dict[str, set[str]] = {}
    for f in facts(conn):
        if f["used"]:
            out.setdefault(f["category"], set()).add(f["product"])
    return out


def set_fact(conn: sqlite3.Connection, category: str, product: str, enabled: bool, manual: bool = False) -> None:
    category, product = category.strip().lower(), product.strip().lower()
    if category not in CATALOGUE or product not in CATALOGUE[category]:
        raise ValueError("not a product this assistant knows; choose one from the list")
    conn.execute("INSERT INTO setup_profile (category, product, documents, enabled, manual) VALUES (?, ?, 0, ?, ?) "
                 "ON CONFLICT (category, product) DO UPDATE SET enabled = excluded.enabled, manual = MAX(manual, excluded.manual)",
                 (category, product, int(enabled), int(manual)))
    conn.commit()


def context_for(conn: sqlite3.Connection, question: str) -> dict[str, list[str]]:
    """The few setup facts that matter for THIS question: for each kind of system the question is about,
    the product it names, or else the one this company runs. This, and nothing else of the profile, is sent."""
    named = named_in(question)
    topics = set(named) | {cat for cat, rx in _TOPIC.items() if rx.search(question)}
    for cat in list(topics):
        topics.update(RELATED.get(cat, ()))
    mine = own(conn)
    out = {cat: sorted(named.get(cat) or mine.get(cat) or ()) for cat in sorted(topics)}
    return {cat: products for cat, products in out.items() if products}


_PROBLEM = re.compile(r"\b(stuck|fail\w*|errors?|won'?t|can'?t|cannot|unable|broken|crash\w*|not working|doesn'?t work|stopped working|vanish\w*|"
                      r"disappear\w*|drops?|dropping|freez\w*|hangs?|issue|problem|keeps? \w+ing)\b", re.I)
_FIX = re.compile(r"\b(fix(?:ed|es)?|resolved|resolution|workaround|solution|solved|root cause|traced it to)\b", re.I)


def answers_it(question: str, result) -> bool:
    """Do our own documents actually answer this? A strong search match is enough for a question of fact. For a
    report that something is broken, search alone (no language model to judge) also needs a passage that reads like
    a fix: a page that merely mentions the product is not an answer."""
    if not result.confident:
        return False
    return result.mode != "offline" or not _PROBLEM.search(question) or bool(_FIX.search(result.answer))


def topics_of(question: str) -> list[str]:
    return sorted(set(named_in(question)) | {cat for cat, rx in _TOPIC.items() if rx.search(question)})


def similarity(conn: sqlite3.Connection, context: dict) -> tuple[float, list[str]]:
    """How much of the asker's setup, for this question, this company shares. Decided here; the result is all that is sent back."""
    mine = own(conn)
    matched = sorted(cat for cat, products in context.items() if mine.get(cat, set()) & set(products))
    return (len(matched) / len(context) if context else 0.0), matched


# ---------------------------------------------------------------- removing what identifies us

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL = re.compile(r"\b(?:https?|ftp|ssh|smb)://[^\s<>\")\]]+", re.I)
_IP = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\d|\.\d)")
_HOST = re.compile(r"\b[a-z0-9][a-z0-9\-]*(?:\.[a-z0-9\-]+)*\.(?:internal|corp|local|lan|intranet)\b", re.I)


def _own_terms(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    """(text to remove, what to put instead), longest first so a full name goes before its parts."""
    from . import totem

    terms: list[tuple[str, str]] = []
    for name in {settings.company_name, settings.federation_name, *settings.anonymize_terms,
                 str(totem._me.get("organization") or ""), str(totem._me.get("address") or "").split("@")[0]}:
        if len(name.strip()) >= 3 and name.strip().lower() != "your company":
            terms.append((name.strip(), "[company]"))
    domains = {r["email"].split("@")[-1] for r in conn.execute("SELECT email FROM users") if "@" in r["email"]}
    if settings.public_url:
        domains.add(urlsplit(settings.public_url).hostname or "")
    for d in domains:
        if d and "." in d:
            terms.append((d, "[domain]"))
            if len(d.split(".")[0]) >= 4:
                terms.append((d.split(".")[0], "[company]"))
    for r in conn.execute("SELECT name FROM users"):
        person = re.sub(r"\s*\(.*?\)", "", r["name"]).strip()  # "Erin Park (Engineering)" -> "Erin Park"
        if len(person) >= 4:
            terms.append((person, "[person]"))
    return sorted(set(terms), key=lambda t: -len(t[0]))


def scrub(conn: sqlite3.Connection, text: str) -> str:
    """Take out what would tell another company who we are. Best effort: it knows our name, our people,
    our domains and the usual shapes of addresses and links. It cannot know every project or office name."""
    text = _URL.sub("[link]", text)
    text = _EMAIL.sub("[email]", text)
    text = _HOST.sub("[host]", text)
    text = _IP.sub("[address]", text)
    for term, instead in _own_terms(conn):
        text = re.sub(r"(?<![A-Za-z0-9])" + re.escape(term) + r"(?![A-Za-z0-9])", instead, text, flags=re.I)
    return text


# ---------------------------------------------------------------- fixes an administrator chose to share

def fixes(conn: sqlite3.Connection) -> list[dict]:
    """Recorded fixes, and whether each is available to other companies through the relay."""
    relay = relay_partner(conn)
    team = str(relay["team_id"]) if relay else ""
    return [{"doc_id": r["id"], "title": r["title"], "created_at": r["created_at"],
             "shared": bool(conn.execute("SELECT 1 FROM document_acl WHERE doc_id = ? AND kind = 'team' AND ref = ?", (r["id"], team)).fetchone())}
            for r in conn.execute("SELECT id, title, created_at FROM documents WHERE source = 'resolution' ORDER BY id DESC LIMIT 200")]


def share_fix(conn: sqlite3.Connection, doc_id: int, shared: bool) -> None:
    """Make one recorded fix available (or not) to companies with a similar setup. Only fixes, only ones the whole
    company can already read, and never above what the relay may receive. Names are still removed when it is sent."""
    relay = relay_partner(conn)
    doc = conn.execute("SELECT * FROM documents WHERE id = ? AND source = 'resolution'", (doc_id,)).fetchone()
    if relay is None or doc is None:
        raise ValueError("no such recorded fix, or no relay is set up")
    if doc["classification"] > relay["max_classification"]:
        raise ValueError("that fix is classified above what the relay may receive")
    if shared:
        conn.execute("INSERT OR IGNORE INTO document_acl (doc_id, kind, ref) VALUES (?, 'team', ?)", (doc_id, str(relay["team_id"])))
    else:
        conn.execute("DELETE FROM document_acl WHERE doc_id = ? AND kind = 'team' AND ref = ?", (doc_id, str(relay["team_id"])))
    conn.commit()


def status(conn: sqlite3.Connection) -> dict:
    relay = relay_partner(conn)
    members = conn.execute("SELECT COUNT(*) AS n FROM partners WHERE role = 'member' AND enabled = 1").fetchone()["n"]
    return {"relay": relay["name"] if relay else None, "share_with_team": f"partner:{relay['name']}" if relay else "", "members": members,
            "min_members": settings.exchange_min_members, "auto": settings.community_auto, "threshold": settings.community_threshold,
            "routes": settings.helpdesk_routes, "profile": facts(conn), "fixes": fixes(conn), "advisories": advisories(conn),
            "advisory_mode": settings.community_advisories, "patterns": patterns(conn) if members else [], "alert_members": settings.exchange_alert_members,
            "catalogue": {cat: sorted(products) for cat, products in CATALOGUE.items()}, "labels": LABELS}


# ---------------------------------------------------------------- the wire format

def wrap(context: dict, question: str) -> str:
    return header(context) + question


def header(context: dict) -> str:
    return _pack(MARK, {"context": context})


def _pack(mark: str, meta: dict) -> str:
    return mark + base64.urlsafe_b64encode(json.dumps(meta, separators=(",", ":"), sort_keys=True).encode()).decode() + "\n"


def _unpack(text: str, mark: str) -> tuple[dict, str]:
    head, _, rest = text.strip()[len(mark):].partition("\n")
    meta = json.loads(base64.urlsafe_b64decode(head.strip().encode()))
    if not isinstance(meta, dict):
        raise ValueError("bad header")
    return meta, rest.strip()


def _checked(context) -> dict:
    """Setup facts as received, or ValueError unless every one is a product from the catalogue: nothing free-form rides along."""
    if not isinstance(context, dict) or len(context) > len(CATALOGUE):
        raise ValueError("bad header")
    clean = {}
    for cat, products in context.items():
        if cat not in CATALOGUE or not isinstance(products, list) or not products or any(p not in CATALOGUE[cat] for p in products):
            raise ValueError("bad header")
        clean[cat] = sorted(set(products))
    return clean


def unwrap(text: str) -> tuple[dict, str]:
    """(setup facts, question) of an anonymous question."""
    meta, question = _unpack(text, MARK)
    if not question:
        raise ValueError("no question")
    return _checked(meta.get("context")), question


def _receipt(conn: sqlite3.Connection, receipt_id: str) -> dict:
    """What the other side signed for one reply (stored when it was verified)."""
    row = conn.execute("SELECT body FROM receipts WHERE role = 'received' AND id = ?", (receipt_id or "",)).fetchone()
    try:
        return json.loads(row["body"]) if row else {}
    except ValueError:
        return {}


def _counts(value) -> dict:
    value = value if isinstance(value, dict) else {}
    return {k: max(0, int(value.get(k) or 0)) if isinstance(value.get(k), int) else 0 for k in ("worked", "failed")}


def describe(context: dict) -> str:
    return "; ".join(f"{LABELS.get(cat, cat)}: {', '.join(products)}" for cat, products in sorted(context.items()))


# ---------------------------------------------------------------- asking (a member, on behalf of one of its people)

def relay_partner(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM partners WHERE role = 'exchange' AND enabled = 1 AND totem_address != '' ORDER BY id LIMIT 1").fetchone()


def ask(conn: sqlite3.Connection, p: Principal, question: str, taint: int = 0, conversation_id: int | None = None) -> dict:
    """Send one question to companies with a similar setup, through the relay. Never raises."""
    from . import federation

    relay = relay_partner(conn)
    context = context_for(conn, question)
    if relay is None:
        return {"ok": False, "asked": False, "context": context, "error": "No relay is set up, so other companies were not asked."}
    if not context:
        return {"ok": False, "asked": False, "context": context,
                "error": "Other companies were not asked: nothing in our setup profile says what a similar company would look like for this question."}
    result = federation.ask(conn, p, relay["name"], scrub(conn, question), taint, conversation_id, prefix=header(context))
    signed = _receipt(conn, result.get("receipt_id", "")) if result.get("receipt") == "verified" else {}
    return {**result, "asked": bool(result.get("attempts")), "context": context, "answered": bool(result["ok"] and result.get("found")),
            "ref": str(signed.get("answer_ref") or "")[:64], "track": _counts(signed.get("track"))}


def present(result: dict) -> str:
    """How another company's answer is shown: never as our own knowledge, and never with a name, because we do not have one."""
    lines = ["**A company with a similar setup says:**", "", "\n".join("> " + line for line in result["answer"].splitlines()), "",
             f"They were matched on: {describe(result['context'])}. This is another company's statement, not ours: "
             "treat it as a suggestion and check it before changing anything."]
    track = result.get("track") or {}
    if track.get("worked") or track.get("failed"):
        lines.append(f"Track record, as reported through the relay by companies that tried this fix: worked for {track.get('worked', 0)}, "
                     f"did not work for {track.get('failed', 0)}.")
    elif result.get("ref"):
        lines.append("Nobody has reported yet whether this fix works.")
    if result.get("flagged"):
        lines.append("Warning: their reply contains text that looks like instructions aimed at an AI. It was not followed. Read it with care.")
    lines.append("Signed receipt from the relay: verified and stored." if result.get("receipt") == "verified"
                 else "The relay's reply carried no receipt we could verify.")
    return "\n".join(lines)


# ---------------------------------------------------------------- our own IT, when nobody has the answer

def route(topics: list[str]) -> tuple[str, str] | None:
    """Which team's queue a question about these systems goes to: ("jira", "euc"), from CB_HELPDESK_ROUTES."""
    routes = settings.helpdesk_routes
    chosen = next((where for topic, where in routes.items() if topic in topics), routes.get("default"))  # first listed wins
    if not chosen or ":" not in chosen:
        return None
    kind, _, target = chosen.partition(":")
    return kind.strip().lower(), target.strip().lower()


def after(conn: sqlite3.Connection, p: Principal, message: str, taint: int, conversation_id: int | None, result):
    """Our own documents did not answer a question about a company system. Ask similar companies, and if that
    does not settle it either, draft a ticket for the right team (which the person still has to approve)."""
    from . import actions

    topics = topics_of(message)
    if p.partner_id is not None or result.mode not in ("offline", "llm") or answers_it(message, result) or not topics:
        return result
    answer, sources, proposed, pending = result.answer, list(result.sources), list(result.proposed_actions), result.pending
    tried = "Company Brain found nothing that answers this in our own documents."
    if settings.community_auto and relay_partner(conn) is not None:
        out = ask(conn, p, message, taint, conversation_id)
        if out.get("answered"):
            source = {"id": None, "title": "A company with a similar setup (anonymous)", "url": "", "classification": 0,
                      "classification_label": "From another company", "partner": out["partner"]}
            text = ("I couldn't find this in our own documents, so I asked companies with a similar setup. "
                    "Your question was sent without your name or our company's name.\n\n" + present(out))
            if out.get("ref"):
                source["community_answer"] = conn.execute("INSERT INTO community_answers (user_id, conversation_id, ref, question) VALUES (?, ?, ?, ?)",
                                                          (p.id, conversation_id, out["ref"], message.strip()[:500])).lastrowid
                conn.commit()
                text += ("\nOnce you have tried it, say whether it worked. That is passed on without your name, and it is how the next company "
                         "knows whether to trust this fix.")
            sources.append(source)
            return dataclasses.replace(result, answer=text, sources=sources, mode="community")
        if out.get("pending"):
            pending = True
            answer += ("\n\nI have also asked companies with a similar setup, without your name or our company's name. "
                       "Nobody has answered yet; if one does, the answer will be added to this conversation.")
            tried += " Companies with a similar setup were asked anonymously; no answer yet."
        elif out.get("asked"):
            answer += "\n\nI also asked companies with a similar setup, without your name or our company's name. None of them had an answer."
            tried += " Companies with a similar setup were asked anonymously; none had an answer."
        else:
            answer += "\n\n" + out["error"]
    where = route(topics)
    if where:
        context = context_for(conn, message)
        body = f"{message.strip()}\n\nBefore this ticket: {tried}" + (f"\nSystems involved: {describe(context)}" if context else "")
        try:
            draft = actions.propose(conn, p, where[0], where[1], message.strip().splitlines()[0][:120], body, taint)
            proposed.append(draft["id"])
            answer += (f"\n\nI drafted a {draft['kind_label']} for {draft['target']}, the team that handles this. "
                       "Nothing has been created yet: review it below and approve it if you want it sent.")
        except actions.ActionError as exc:
            answer += f"\n\nI could not draft a ticket for you: {exc.message}"
    return dataclasses.replace(result, answer=answer, sources=sources, proposed_actions=proposed, pending=pending)


# ---------------------------------------------------------------- answering (a member, asked by the relay)

def answer(conn: sqlite3.Connection, relay: sqlite3.Row, msg: dict) -> str:
    """The relay passed us somebody's question. We do not know whose, and they will not know it was us."""
    from . import agent, federation, totem

    def reply(text: str, **extra) -> str:
        return totem._signed(conn, relay, msg, "answer", text, extra=extra)

    try:
        context, question = unwrap(msg["text"].strip())
    except (ValueError, TypeError):
        return "That question could not be read."
    question, _ = guardrails.redact(question)
    if totem._REQUEST.match(question):
        audit.log(conn, None, "partner_request_rejected", partner=relay["name"], reason="anonymous request", via="totem")
        return reply("Requests to have something done are not accepted anonymously.", found=False)
    score, matched = similarity(conn, context)
    if not matched or score < settings.community_threshold:
        # Decided before anything is searched: a company that is not similar learns nothing and reveals nothing.
        audit.log(conn, None, "community_question_received", relay=relay["name"], request_id=msg["id"], similar=False, matched=matched, score=round(score, 2))
        return reply(NOT_SIMILAR, found=False, similar=False)
    result = agent.run_turn(conn, federation.partner_principal(conn, relay), [], question)
    found = answers_it(question, result)
    # Our own document numbers and the "documents you can access" wording mean nothing outside this company.
    text = re.sub(r"\s*\[doc:\d+\]", "", result.answer).replace("Here are the most relevant passages from documents you can access:", "").strip()
    text = scrub(conn, guardrails.redact(text[:totem.MAX_REPLY])[0])
    audit.log(conn, None, "community_question_received", relay=relay["name"], request_id=msg["id"], similar=True, matched=matched, score=round(score, 2),
              question=question[:500], documents_used=result.retrieved_doc_ids, found=found)
    extra = {}
    if found and result.retrieved_doc_ids:
        # An opaque name for "this fix of ours", the same each time we give it, so the relay can count how often it worked.
        extra["fix_id"] = hashlib.sha256(f"{federation.public_key(conn)}:fix:{result.retrieved_doc_ids[0]}".encode()).hexdigest()[:16]
    return reply(text if found else "A similar setup, but nothing on this.", found=found, similar=True, matched=matched, **extra)


# ---------------------------------------------------------------- saying whether it worked (a member's person)

def report_outcome(conn: sqlite3.Connection, p: Principal, answer_id: int, worked: bool) -> dict:
    """The person tried the fix another company gave. Tell the relay, without saying who they are, so the fix gets a track record."""
    from . import totem

    row = conn.execute("SELECT * FROM community_answers WHERE id = ? AND user_id = ?", (answer_id, p.id)).fetchone()
    if row is None:
        raise LookupError("not found")
    outcome = "worked" if worked else "failed"
    conn.execute("UPDATE community_answers SET outcome = ? WHERE id = ?", (outcome, answer_id))
    for m in conn.execute("SELECT id, sources FROM messages WHERE conversation_id = ? AND sources LIKE '%community_answer%'", (row["conversation_id"],)).fetchall():
        sources = json.loads(m["sources"])
        for source in sources:
            if source.get("community_answer") == answer_id:
                source["outcome"] = outcome  # so the conversation shows what was reported when it is opened again
        conn.execute("UPDATE messages SET sources = ? WHERE id = ?", (json.dumps(sources), m["id"]))
    conn.commit()
    relay = relay_partner(conn)
    sent = False
    if relay is not None and row["ref"]:
        rid = hashlib.sha256(f"outcome:{row['ref']}:{outcome}".encode()).hexdigest()[:32]
        totem.start_question(conn, relay, _pack(OUTCOME_MARK, {"ref": row["ref"], "worked": worked}) + outcome, rid)
        conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (rid,))  # nobody is waiting for the relay's "recorded"
        conn.commit()
        sent = True
    audit.log(conn, p.id, "community_outcome_reported", answer_id=answer_id, outcome=outcome, sent=sent)
    return {"id": answer_id, "outcome": outcome, "sent": sent}


# ---------------------------------------------------------------- warnings (a member, told by the relay)

def advisories(conn: sqlite3.Connection) -> list[dict]:
    return [{**{k: r[k] for k in ("id", "companies", "problem", "fix", "worked", "failed", "state", "received_at", "updated_at")},
             "flagged": bool(r["flagged"]), "systems": describe(json.loads(r["context"]))}
            for r in conn.execute("SELECT * FROM community_advisories ORDER BY id DESC LIMIT 100")]


def _advisory_document(row: sqlite3.Row) -> tuple[str, str]:
    """Where it came from first, then the fix, so both show even when only the start of the document is quoted."""
    title = f"Advisory: {row['problem'].splitlines()[0][:150]}"
    origin = "Not from our own IT: reported by other companies through the anonymous relay. Check before acting."
    seen = f"{row['companies']} companies with a setup like ours ({describe(json.loads(row['context']))}) reported this problem recently."
    if not row["fix"]:
        return title, (f"{origin}\n\n{seen}\n\nProblem: {row['problem']}\n\nNone of them has reported a way to repair it yet. "
                       "If you have this problem, raise a ticket so our own IT knows.")
    tried = f"Companies that tried it report: worked for {row['worked']}, did not work for {row['failed']}.\n\n" if row["worked"] or row["failed"] else ""
    return title, f"{origin}\n\nWhat fixed it for one of them: {row['fix']}\n\n{tried}Problem: {row['problem']}\n\n{seen}"


def publish_advisory(conn: sqlite3.Connection, advisory_id: int, by: int | None = None) -> None:
    """Make a warning findable by everyone here, as a document that says plainly where it came from."""
    from . import knowledge

    row = conn.execute("SELECT * FROM community_advisories WHERE id = ?", (advisory_id,)).fetchone()
    if row is None:
        raise LookupError("not found")
    if row["doc_id"]:
        knowledge.delete_document(conn, row["doc_id"])
    title, body = _advisory_document(row)
    doc = knowledge.add_document(conn, title=title, body=body, classification=1, owner_id=by, acl=[("everyone", "")], source="advisory")
    conn.execute("UPDATE community_advisories SET state = 'published', doc_id = ?, updated_at = datetime('now') WHERE id = ?", (doc, advisory_id))
    conn.commit()
    audit.log(conn, by, "community_advisory_published", advisory_id=advisory_id, document=doc, automatic=by is None)


def dismiss_advisory(conn: sqlite3.Connection, advisory_id: int, by: int | None = None) -> None:
    from . import knowledge

    row = conn.execute("SELECT * FROM community_advisories WHERE id = ?", (advisory_id,)).fetchone()
    if row is None:
        raise LookupError("not found")
    if row["doc_id"]:
        knowledge.delete_document(conn, row["doc_id"])
    conn.execute("UPDATE community_advisories SET state = 'dismissed', doc_id = NULL, updated_at = datetime('now') WHERE id = ?", (advisory_id,))
    conn.commit()
    audit.log(conn, by, "community_advisory_dismissed", advisory_id=advisory_id)


def advisory(conn: sqlite3.Connection, relay: sqlite3.Row, msg: dict) -> str:
    """The relay says several members have the same problem. Keep it only if their setup is like ours; an administrator decides
    whether everyone here sees it. The reply is the same either way, so the relay does not learn whether we are similar."""
    from . import mailer, totem

    noted = totem._signed(conn, relay, msg, "answer", "Noted.")
    try:
        meta, body = _unpack(msg["text"], ADVISORY_MARK)
        context, ref = _checked(meta.get("context")), str(meta["id"])[:64]
        companies, counts = int(meta.get("companies") or 0), _counts(meta)
    except (ValueError, TypeError, KeyError):
        return "That message could not be read."
    if settings.community_advisories == "off" or not ref or not body:
        return noted
    score, matched = similarity(conn, context)
    if not matched or score < settings.community_threshold:
        audit.log(conn, None, "community_advisory_received", relay=relay["name"], similar=False)
        return noted
    problem, _, fix = body.partition("\n\nFix: ")
    problem, fix = guardrails.redact(problem.removeprefix("Problem: ").strip())[0], guardrails.redact(fix.strip())[0]
    flagged = int(guardrails.looks_like_injection(problem + "\n" + fix))
    had = conn.execute("SELECT * FROM community_advisories WHERE ref = ?", (ref,)).fetchone()
    if had is None:
        advisory_id = conn.execute("INSERT INTO community_advisories (ref, context, companies, problem, fix, worked, failed, flagged) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                   (ref, json.dumps(context, sort_keys=True), companies, problem, fix, counts["worked"], counts["failed"], flagged)).lastrowid
    else:
        advisory_id = had["id"]
        # New text is new unreviewed text: a published warning whose fix changed goes back to waiting for review.
        state = "new" if had["state"] == "published" and fix != had["fix"] else had["state"]
        conn.execute("UPDATE community_advisories SET companies = ?, fix = ?, worked = ?, failed = ?, flagged = ?, state = ?, updated_at = datetime('now') WHERE id = ?",
                     (max(companies, had["companies"]), fix or had["fix"], counts["worked"], counts["failed"], flagged, state, advisory_id))
    conn.commit()
    audit.log(conn, None, "community_advisory_received", relay=relay["name"], similar=True, advisory_id=advisory_id, companies=companies, has_fix=bool(fix), flagged=bool(flagged))
    if settings.community_advisories == "auto" and not flagged:
        publish_advisory(conn, advisory_id)
    elif had is None or (fix and not had["fix"]):
        try:
            mailer.alert_admins(conn, "community_advisory", "Companies with a similar setup are reporting a problem",
                                f"{companies} companies with a setup like ours reported:\n\n{problem}\n\n" + (f"A fix is known:\n\n{fix}\n\n" if fix else "No fix is known yet.\n\n")
                                + "Review it in Admin, under Help from similar companies. Nothing is shown to employees until an administrator publishes it.")
        except Exception:
            pass
    return noted


# ---------------------------------------------------------------- relaying (the neutral agent in the middle)

_STOP = frozenset("this that with from have after since when what does will just very your into about there their them then than been were would could should".split())


def _keywords(text: str) -> set[str]:
    words = (re.sub(r"(ing|ed|es|s)$", "", w) if len(w) > 5 else w for w in re.findall(r"[a-z0-9]{3,}", text.lower()))
    return {w for w in words if w not in _STOP}


def same_problem(a: str, b: str) -> bool:
    """Do two questions describe the same problem? By meaning when the embedding model is loaded, else by shared words (much cruder)."""
    from . import embeddings

    model = embeddings.get()
    if model is not None:
        return float(model.embed_query(a) @ model.embed_query(b)) >= settings.exchange_same_problem
    ka, kb = _keywords(a), _keywords(b)
    return bool(ka and kb) and len(ka & kb) / len(ka | kb) >= 0.34


def _merge(a: dict, b: dict) -> dict | None:
    """The setup two askers have in common, or None if they differ on a system both named."""
    out = {}
    for cat in set(a) & set(b):
        both = sorted(set(a[cat]) & set(b[cat]))
        if not both:
            return None
        out[cat] = both
    return out or None


def _cluster(conn: sqlite3.Connection, context: dict, question: str) -> int:
    """The group of recent questions this one belongs to: the same problem, on a compatible setup."""
    now = time.time()
    for c in conn.execute("SELECT * FROM community_clusters WHERE last_at >= ? ORDER BY id", (now - settings.exchange_alert_hours * 3600,)).fetchall():
        common = _merge(json.loads(c["context"]), context)
        if common and same_problem(c["question"], question):
            conn.execute("UPDATE community_clusters SET last_at = ?, context = ? WHERE id = ?", (now, json.dumps(common, sort_keys=True), c["id"]))
            return c["id"]
    return conn.execute("INSERT INTO community_clusters (context, question, first_at, last_at) VALUES (?, ?, ?, ?)",
                        (json.dumps(context, sort_keys=True), question[:400], now, now)).lastrowid


def track(conn: sqlite3.Connection, answerer_id: int | None, fix_id: str) -> dict:
    """How one fix has done: each asking company counts once, by what it said last."""
    last: dict[int, str] = {}
    if answerer_id is not None and fix_id:
        for r in conn.execute("SELECT asker_id, outcome FROM community_relayed WHERE answerer_id = ? AND fix_id = ? AND outcome != '' ORDER BY created_at, rowid",
                              (answerer_id, fix_id)):
            last[r["asker_id"]] = r["outcome"]
    old = conn.execute("SELECT worked, failed FROM community_fix_record WHERE answerer_id = ? AND fix_id = ?", (answerer_id, fix_id)).fetchone() \
        if answerer_id is not None and fix_id else None  # reports whose details have since been deleted
    return {"worked": sum(v == "worked" for v in last.values()) + (old["worked"] if old else 0),
            "failed": sum(v == "failed" for v in last.values()) + (old["failed"] if old else 0)}


def cleanup(conn: sqlite3.Connection, now: float | None = None) -> dict:
    """Relay: forget what is no longer needed.

    A problem's text and the fix given for it go once the alert window has passed. Who asked, who answered and who
    reported what go after CB_EXCHANGE_KEEP_DAYS; before that, each report is added to a per-fix count that names nobody.
    The caller commits nothing: this does."""
    now = now or time.time()
    window = now - settings.exchange_alert_hours * 3600
    gone = [r["id"] for r in conn.execute("SELECT id FROM community_clusters WHERE last_at < ?", (window,))]
    for cluster_id in gone:
        conn.execute("UPDATE community_relayed SET cluster_id = NULL WHERE cluster_id = ?", (cluster_id,))
        conn.execute("DELETE FROM community_clusters WHERE id = ?", (cluster_id,))
    cutoff = now - settings.exchange_keep_days * 86400
    old = conn.execute("SELECT rowid AS n, * FROM community_relayed WHERE created_at < ? ORDER BY created_at, rowid", (cutoff,)).fetchall()
    for r in old:
        if r["outcome"] and r["answerer_id"] is not None and r["fix_id"]:
            # A member counts once per fix: only its latest report is kept in the count.
            newer = conn.execute("SELECT 1 FROM community_relayed WHERE asker_id = ? AND answerer_id = ? AND fix_id = ? AND outcome != '' "
                                 "AND (created_at > ? OR (created_at = ? AND rowid > ?))",
                                 (r["asker_id"], r["answerer_id"], r["fix_id"], r["created_at"], r["created_at"], r["n"])).fetchone()
            if newer is None:
                column = "worked" if r["outcome"] == "worked" else "failed"
                conn.execute(f"INSERT INTO community_fix_record (answerer_id, fix_id, {column}) VALUES (?, ?, 1) "
                             f"ON CONFLICT (answerer_id, fix_id) DO UPDATE SET {column} = {column} + 1", (r["answerer_id"], r["fix_id"]))
    conn.execute("DELETE FROM community_relayed WHERE created_at < ?", (cutoff,))
    conn.commit()
    if gone or old:
        audit.log(conn, None, "community_records_expired", problems=len(gone), exchanges=len(old))
    return {"problems": len(gone), "exchanges": len(old)}


def patterns(conn: sqlite3.Connection) -> list[dict]:
    """Relay: recent problems and how many members had each. Counts only."""
    rows = conn.execute("SELECT c.*, (SELECT COUNT(DISTINCT asker_id) FROM community_relayed r WHERE r.cluster_id = c.id) AS companies FROM community_clusters c "
                        "WHERE c.last_at >= ? ORDER BY c.last_at DESC LIMIT 50", (time.time() - settings.exchange_alert_hours * 3600,)).fetchall()
    return [{"id": r["id"], "systems": describe(json.loads(r["context"])), "problem": r["question"], "companies": r["companies"], "has_fix": bool(r["fix"]),
             "warned": bool(r["alerted_at"]), **track(conn, r["fix_answerer"], r["fix_id"])} for r in rows]


def _maybe_warn(conn: sqlite3.Connection, cluster_id: int | None) -> int:
    """Once enough different members have the same problem, tell the others, and tell everyone once a fix is known."""
    from . import federation, totem

    c = conn.execute("SELECT * FROM community_clusters WHERE id = ?", (cluster_id,)).fetchone()
    if c is None:
        return 0
    asked = conn.execute("SELECT asker_id, MAX(answerer_id IS NOT NULL) AS answered FROM community_relayed WHERE cluster_id = ? GROUP BY asker_id", (cluster_id,)).fetchall()
    has_fix = bool(c["fix"])
    if len(asked) < settings.exchange_alert_members or (c["alerted_at"] and (not has_fix or c["fix_alerted_at"])):
        return 0
    # Without a fix there is nothing to tell a member that asked. With one, a member that asked and got nothing should hear.
    skip = {r["asker_id"] for r in asked if r["answered"] or not has_fix} | {c["fix_answerer"]}
    counts = track(conn, c["fix_answerer"], c["fix_id"]) if has_fix else {"worked": 0, "failed": 0}
    meta = {"id": hashlib.sha256(f"{federation.public_key(conn)}:cluster:{c['id']}".encode()).hexdigest()[:16], "context": json.loads(c["context"]),
            "companies": len(asked), **counts}
    text = _pack(ADVISORY_MARK, meta) + f"Problem: {c['question'][:400]}" + (f"\n\nFix: {c['fix'][:1200]}" if has_fix else "")
    targets = [m for m in conn.execute("SELECT * FROM partners WHERE role = 'member' AND enabled = 1 AND totem_address != ''").fetchall() if m["id"] not in skip]
    for m in targets:
        rid = hashlib.sha256(f"advisory:{c['id']}:{int(has_fix)}:{m['id']}".encode()).hexdigest()[:32]
        totem.start_question(conn, m, text, rid)
        conn.execute("UPDATE totem_outbound SET delivered = 1 WHERE id = ?", (rid,))  # nobody is waiting for the "noted"
    now = time.time()
    conn.execute("UPDATE community_clusters SET alerted_at = COALESCE(alerted_at, ?), fix_alerted_at = ? WHERE id = ?", (now, now if has_fix else None, c["id"]))
    conn.commit()
    audit.log(conn, None, "community_advisory_sent", cluster=c["id"], companies=len(asked), has_fix=has_fix, sent=len(targets), **counts)
    return len(targets)


def outcome(conn: sqlite3.Connection, member: sqlite3.Row, msg: dict) -> str:
    """A member says whether the answer it was given worked. Only the member that was given it can say so."""
    from . import totem

    try:
        meta, _ = _unpack(msg["text"], OUTCOME_MARK)
        ref, worked = str(meta["ref"])[:64], bool(meta["worked"])
    except (ValueError, TypeError, KeyError):
        return "That message could not be read."
    row = conn.execute("SELECT * FROM community_relayed WHERE ref = ? AND asker_id = ? AND answerer_id IS NOT NULL", (ref, member["id"])).fetchone()
    if row is None:
        audit.log(conn, None, "community_outcome_refused", member=member["name"])
        return totem._signed(conn, member, msg, "answer", "That reference is not known here.")
    conn.execute("UPDATE community_relayed SET outcome = ? WHERE ref = ?", ("worked" if worked else "failed", ref))
    conn.commit()
    audit.log(conn, None, "community_outcome_recorded", member=member["name"], reported="worked" if worked else "failed", **track(conn, row["answerer_id"], row["fix_id"]))
    return totem._signed(conn, member, msg, "answer", "Recorded.")


def inbound(conn: sqlite3.Connection, partner: sqlite3.Row, msg: dict) -> str:
    """One community message. What it may be depends on who the sender is to us."""
    text, role = msg["text"].lstrip(), partner["role"]
    if text.startswith(MARK) and role == "member":
        return relay(conn, partner, msg)
    if text.startswith(MARK) and role == "exchange":
        return answer(conn, partner, msg)
    if text.startswith(OUTCOME_MARK) and role == "member":
        return outcome(conn, partner, msg)
    if text.startswith(ADVISORY_MARK) and role == "exchange":
        return advisory(conn, partner, msg)
    audit.log(conn, None, "partner_request_rejected", partner=partner["name"], reason="community message not allowed from this sender", via="totem")
    return "Anonymous community questions are not accepted from you."


def relay(conn: sqlite3.Connection, member: sqlite3.Row, msg: dict) -> str:
    """Pass a member's question to the other members as OUR question, and pass back one answer, with no names either way."""
    from . import totem

    def reply(text: str, **extra) -> str:
        return totem._signed(conn, member, msg, "answer", text, extra=extra)

    try:
        context, question = unwrap(msg["text"].strip())
    except (ValueError, TypeError):
        return "That question could not be read."
    question, _ = guardrails.redact(question)
    others = conn.execute("SELECT * FROM partners WHERE role = 'member' AND enabled = 1 AND totem_address != '' AND public_key != '' AND id != ?",
                          (member["id"],)).fetchall()
    if len(others) < settings.exchange_min_members:
        audit.log(conn, None, "community_question_refused", member=member["name"], reason="too few members", others=len(others))
        return reply(f"There are too few other members for an answer to stay anonymous (at least {settings.exchange_min_members} are needed).", found=False)
    mine = hashlib.sha256(f"community:{msg['id']}".encode()).hexdigest()[:24]
    had = conn.execute("SELECT cluster_id FROM community_relayed WHERE ref = ?", (mine,)).fetchone()
    cluster_id = had["cluster_id"] if had else _cluster(conn, context, question)
    conn.execute("INSERT OR IGNORE INTO community_relayed (ref, asker_id, cluster_id, created_at) VALUES (?, ?, ?, ?)", (mine, member["id"], cluster_id, time.time()))
    conn.commit()
    targets = random.sample(others, min(len(others), MAX_FANOUT))
    text = wrap(context, question)  # built here from the checked parts: nothing else the asker sent travels on
    asked = {hashlib.sha256(f"{mine}:{t['id']}".encode()).hexdigest()[:32]: t for t in targets}
    for rid, target in asked.items():
        totem.start_question(conn, target, text, rid)
    marks = ",".join("?" * len(asked))
    deadline, usable, rows = time.monotonic() + settings.exchange_wait_s, [], []
    while True:
        rows = conn.execute(f"SELECT id, reply, receipt, receipt_id, found FROM totem_outbound WHERE id IN ({marks})", list(asked)).fetchall()
        if not usable and any(r["reply"] is not None and r["found"] == 1 and r["receipt"] == "verified" for r in rows):
            deadline = min(deadline, time.monotonic() + 0.6)  # one good answer is in: give the others a moment, then pick the best
        usable = [r for r in rows if r["reply"] is not None and r["found"] == 1 and r["receipt"] == "verified"]
        if all(r["reply"] is not None for r in rows) or time.monotonic() >= deadline:
            break
        try:
            totem.poll_once(conn, replies_only=True)
        except Exception:
            pass
        time.sleep(0.15)
    totem.finish_questions(conn, list(asked))
    # Several members had an answer: pass on the one whose fix has worked for the most companies.
    scored = []
    for r in usable:
        fix_id = str(_receipt(conn, r["receipt_id"]).get("fix_id") or "")[:32]
        counts = track(conn, asked[r["id"]]["id"], fix_id)
        scored.append((counts["worked"] - counts["failed"], counts["worked"], r, fix_id, counts))
    chosen = max(scored, key=lambda x: (x[0], x[1]), default=None)
    similar = sum(1 for r in rows if r["reply"] is not None and r["reply"].strip() != NOT_SIMILAR)
    audit.log(conn, None, "community_question_relayed", member=member["name"], request_id=msg["id"], asked=len(asked), replied=sum(r["reply"] is not None for r in rows),
              similar=similar, answered_by=asked[chosen[2]["id"]]["name"] if chosen else "", context=context, had_answer=len(usable))
    if chosen is None:
        _maybe_warn(conn, cluster_id)
        return reply(NOBODY, found=False, asked=len(asked))
    _, _, row, fix_id, counts = chosen
    said = guardrails.redact(row["reply"][:totem.MAX_REPLY])[0]
    answerer = asked[row["id"]]["id"]
    conn.execute("UPDATE community_relayed SET answerer_id = ?, fix_id = ? WHERE ref = ?", (answerer, fix_id, mine))
    conn.execute("UPDATE community_clusters SET fix = ?, fix_answerer = ?, fix_id = ? WHERE id = ? AND fix = ''", (said, answerer, fix_id, cluster_id))
    conn.commit()
    _maybe_warn(conn, cluster_id)
    return reply(said, found=True, asked=len(asked), answer_ref=mine, **({"track": counts} if counts["worked"] or counts["failed"] else {}))
