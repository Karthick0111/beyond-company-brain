"""'What is the latest on X?' answered from everything this person may read.

Ordinary search ranks by how well a passage matches. A status question wants the same
matches ordered by time: the newest ticket, chat, page, pull request or email about the
project first, whichever team's tools it lives in. This module does that and nothing
else. It adds no access of its own: candidates come from knowledge.search, which only
ever returns what the asker is allowed to read, so two people asking the same question
get different updates.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta, timezone

from . import knowledge
from .access import Principal, label
from .config import settings

SOURCES = {
    "gdrive": "Google Drive", "slack": "Slack", "confluence": "Confluence", "notion": "Notion", "jira": "Jira",
    "github": "GitHub", "linear": "Linear", "servicenow": "ServiceNow", "email": "Email", "msteams": "Microsoft Teams",
    "sharepoint": "SharePoint", "resolution": "Recorded fix", "advisory": "Warning from similar companies",
}
CANDIDATES = 40
LIMIT = 8

_ASK = re.compile(
    r"\b(?:latest|updates?|status|progress|news|recap|catch me up|bring me up to (?:date|speed)|where are we|where do we stand|"
    r"what(?:'s| is| has| have)? (?:been )?(?:happening|going on|new|changed|the state))\b[^?.!]{0,40}?"
    r"\b(?:on|about|with|for|of|in|regarding)\s+(?P<topic>[^?.!\n]{2,120})",
    re.I,
)
_LEAD = re.compile(r"^(?:the|our|my|a|an|this|that|project|initiative|programme|program|workstream|latest|update|updates|status|progress|on|of|about)\s+", re.I)
_TAIL = re.compile(
    r"\s+(?:project|initiative|workstream|update|updates|status|progress|please|thanks|right now|so far|lately|recently|today|this (?:week|month|quarter|sprint)|"
    r"(?:in|over|for) the (?:last|past) \d+ days?|(?:last|past) \d+ days?|since (?:last|yesterday)\b.*)$", re.I)
_NOT_A_TOPIC = {"team", "reports", "report", "direct reports", "people", "staff", "group", "subordinates", "work", "plate", "it", "this", "that", "things"}


def asked(message: str) -> tuple[str, int | None] | None:
    """(topic, days) when the message asks for the latest on something; None otherwise."""
    found = _ASK.search(message)
    if not found:
        return None
    days = None
    lower = message.lower()
    stated = re.search(r"(?:last|past) (\d+) days?", lower)
    if stated:
        days = int(stated.group(1))
    elif "today" in lower:
        days = 1
    elif "this week" in lower or "this sprint" in lower:
        days = 7
    elif "this month" in lower:
        days = 30
    elif "this quarter" in lower:
        days = 90
    topic = clean(found.group("topic"))
    if len(topic) < 2 or topic.lower() in _NOT_A_TOPIC:
        return None
    return topic, days


def clean(topic: str) -> str:
    """The topic without filler around it: "the Kestrel project" and "project Kestrel" are both "Kestrel".
    Left in, a word like "project" would make only the documents that happen to contain it count as a match."""
    topic = str(topic or "").strip(" \t\"'`,;:?.!")
    for _ in range(3):
        topic = _TAIL.sub("", _LEAD.sub("", topic)).strip(" \t\"'`,;:?.!")
    return topic


def _day(value: str | None) -> str:
    return str(value or "")[:10]


def topic_update(conn: sqlite3.Connection, p: Principal, topic: str, days: int | None = None) -> dict:
    """The newest things `p` may read about `topic`. Looks back `days`; when nothing that recent
    exists it returns the newest older items and says so, rather than nothing."""
    days = max(1, min(int(days or settings.topic_update_days), 365))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    topic = clean(topic) or str(topic or "").strip()
    hits = knowledge.search(conn, p, topic, k=CANDIDATES)
    strong = [h for h in hits if h.get("match") != "weak"]
    docs: dict[int, dict] = {}
    for h in strong or hits:
        docs.setdefault(h["doc_id"], h)  # best passage of each document
    ordered = sorted(docs.values(), key=lambda h: str(h.get("changed_at") or ""), reverse=True)
    recent = [h for h in ordered if _day(h.get("changed_at")) >= since]
    chosen = (recent or ordered)[:LIMIT]
    status = {}
    if chosen:
        marks = ",".join("?" * len(chosen))
        for r in conn.execute(f"SELECT doc_id, status FROM work_items WHERE doc_id IN ({marks}) AND status != ''", [h["doc_id"] for h in chosen]):
            status[r["doc_id"]] = r["status"]
    items = [{
        "doc_id": h["doc_id"], "title": h["title"], "url": h.get("url", ""), "when": _day(h.get("changed_at")),
        "source": SOURCES.get(h.get("connector") or h.get("source") or "", "Company document"), "status": status.get(h["doc_id"], ""),
        "text": h["text"], "classification": h["classification"], "classification_label": label(h["classification"]),
        "flagged": bool(h["flagged"]),
    } for h in chosen]
    return {"topic": topic, "days": days, "items": items, "weak": bool(hits) and not strong, "older": bool(chosen) and not recent,
            "more": max(0, len(recent or ordered) - len(chosen))}


def as_text(update: dict) -> str:
    """The update as chat text, for when no model is available to write it up."""
    topic, items = update["topic"], update["items"]
    if not items:
        return f"I couldn't find anything about {topic} in what you have access to."
    if update["weak"]:
        head = f"I'm not sure any of this is about {topic}. These are the closest recent items you have access to, newest first:"
    elif update["older"]:
        head = f"Nothing about {topic} has changed in the last {update['days']} days in what you have access to. The most recent before that, newest first:"
    else:
        head = f"Latest on {topic} from the last {update['days']} days, newest first, from what you have access to:"
    lines = [head]
    for i in items:
        excerpt = " ".join(i["text"].split())
        excerpt = excerpt if len(excerpt) <= 240 else excerpt[:240].rsplit(" ", 1)[0] + " ..."
        status = f" ({i['status']})" if i["status"] else ""
        lines.append(f"\n**{i['when']} · {i['source']}** · {i['title']}{status} [doc:{i['doc_id']}]\n{excerpt}")
    if update["more"]:
        lines.append(f"\nand {update['more']} more item(s).")
    return "\n".join(lines)
