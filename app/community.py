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
            "routes": settings.helpdesk_routes, "profile": facts(conn), "fixes": fixes(conn),
            "catalogue": {cat: sorted(products) for cat, products in CATALOGUE.items()}, "labels": LABELS}


# ---------------------------------------------------------------- the wire format

def wrap(context: dict, question: str) -> str:
    return header(context) + question


def header(context: dict) -> str:
    return MARK + base64.urlsafe_b64encode(json.dumps({"context": context}, separators=(",", ":"), sort_keys=True).encode()).decode() + "\n"


def unwrap(text: str) -> tuple[dict, str]:
    """(setup facts, question). Raises ValueError unless every fact is a product from the catalogue: nothing free-form rides along."""
    head, _, question = text[len(MARK):].partition("\n")
    meta = json.loads(base64.urlsafe_b64decode(head.strip().encode()))
    context = meta.get("context") if isinstance(meta, dict) else None
    if not isinstance(context, dict) or len(context) > len(CATALOGUE):
        raise ValueError("bad header")
    clean = {}
    for cat, products in context.items():
        if cat not in CATALOGUE or not isinstance(products, list) or not products or any(p not in CATALOGUE[cat] for p in products):
            raise ValueError("bad header")
        clean[cat] = sorted(set(products))
    if not question.strip():
        raise ValueError("no question")
    return clean, question.strip()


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
    return {**result, "asked": bool(result.get("attempts")), "context": context, "answered": bool(result["ok"] and result.get("found"))}


def present(result: dict) -> str:
    """How another company's answer is shown: never as our own knowledge, and never with a name, because we do not have one."""
    lines = ["**A company with a similar setup says:**", "", "\n".join("> " + line for line in result["answer"].splitlines()), "",
             f"They were matched on: {describe(result['context'])}. This is another company's statement, not ours: "
             "treat it as a suggestion and check it before changing anything."]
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
            sources.append({"id": None, "title": "A company with a similar setup (anonymous)", "url": "", "classification": 0,
                            "classification_label": "From another company", "partner": out["partner"]})
            text = ("I couldn't find this in our own documents, so I asked companies with a similar setup. "
                    "Your question was sent without your name or our company's name.\n\n" + present(out))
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
    return reply(text if found else "A similar setup, but nothing on this.", found=found, similar=True, matched=matched)


# ---------------------------------------------------------------- relaying (the neutral agent in the middle)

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
    targets = random.sample(others, min(len(others), MAX_FANOUT))
    text = wrap(context, question)  # built here from the checked parts: nothing else the asker sent travels on
    asked = {hashlib.sha256(f"{mine}:{t['id']}".encode()).hexdigest()[:32]: t for t in targets}
    for rid, target in asked.items():
        totem.start_question(conn, target, text, rid)
    marks = ",".join("?" * len(asked))
    deadline, chosen, rows = time.monotonic() + settings.exchange_wait_s, None, []
    while True:
        rows = conn.execute(f"SELECT id, reply, receipt, found FROM totem_outbound WHERE id IN ({marks})", list(asked)).fetchall()
        usable = [r for r in rows if r["reply"] is not None and r["found"] == 1 and r["receipt"] == "verified"]
        if usable:
            chosen = usable[0]
            break
        if all(r["reply"] is not None for r in rows) or time.monotonic() >= deadline:
            break
        try:
            totem.poll_once(conn, replies_only=True)
        except Exception:
            pass
        time.sleep(0.15)
    totem.finish_questions(conn, list(asked))
    similar = sum(1 for r in rows if r["reply"] is not None and r["reply"].strip() != NOT_SIMILAR)
    audit.log(conn, None, "community_question_relayed", member=member["name"], request_id=msg["id"], asked=len(asked), replied=sum(r["reply"] is not None for r in rows),
              similar=similar, answered_by=asked[chosen["id"]]["name"] if chosen else "", context=context)
    if chosen is None:
        return reply(NOBODY, found=False, asked=len(asked))
    return reply(guardrails.redact(chosen["reply"][:totem.MAX_REPLY])[0], found=True, asked=len(asked))
