"""'What is the latest on X?' in chat: newest first, from every source, and only what the asker may read."""
import dataclasses
from datetime import datetime, timedelta, timezone

import pytest

from app import agent, knowledge, reporting, updates
from app.connectors.base import ExternalDoc, SyncStats, apply_sync, changed_when
from tests.test_reporting import line  # noqa: F401  (Dave <- Bob <- Alice, Dave <- Carol <- Erin)

ALICE, CAROL = "alice@acme.test", "carol@acme.test"
EVERYONE = [("everyone", "")]


def ago(days: int, fmt: str = "%Y-%m-%dT09:00:00Z") -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime(fmt)


def item(source, key, title, body, acl, **more):
    return source, ExternalDoc(external_id=f"{source}:{key}", title=title, url=f"https://{source}.test/{key}", acl=acl,
                               version=more.pop("version", "v1"), load_body=lambda: body, **more)


def sources():
    return [
        item("github", "pr12", "shop#12: Kestrel payment retries (PR)", "Retries failed Kestrel payments three times.", [("email", ALICE)],
             updated=ago(0), status="Open", authors=(ALICE,)),
        item("slack", f"C1:{ago(1, '%Y-%m-%d')}", "Slack #kestrel", "dave: the Kestrel launch moved to Friday", [("email", ALICE), ("email", "dave@acme.test")]),
        item("jira", "KES-1", "KES-1: Kestrel checkout redesign", "Redesign the Kestrel checkout page.", EVERYONE,
             updated=ago(2), status="In Progress", assignees=(ALICE,)),
        item("gdrive", "budget", "Kestrel budget", "Kestrel budget is 40k for the quarter.", [("email", CAROL)], version=ago(3)),
        item("email", "quote", "Kestrel vendor quote", "The vendor quote for Kestrel hosting arrived.", EVERYONE, updated=ago(4), authors=(ALICE,)),
        item("confluence", "plan", "Kestrel plan", "The original Kestrel plan from the kickoff.", EVERYONE, updated=ago(100)),
        item("notion", "osprey", "Osprey retro", "Osprey shipped. Nothing here about the other bird.", EVERYONE, updated=ago(200)),
    ]


@pytest.fixture()
def kestrel(conn, line):
    names = set()
    for source, doc in sources():
        names.add("upd-" + source)
        apply_sync(conn, "upd-" + source, [doc], SyncStats())
    yield
    for name in names:
        for row in conn.execute("SELECT id FROM documents WHERE connector = ?", (name,)).fetchall():
            knowledge.delete_document(conn, row["id"])
    conn.commit()


def titles(conn, who, name, topic="Kestrel", days=None):
    return [i["title"] for i in updates.topic_update(conn, who(name), topic, days)["items"]]


def test_newest_first_across_sources_and_only_what_each_person_may_read(conn, who, kestrel):
    assert titles(conn, who, "alice") == ["shop#12: Kestrel payment retries (PR)", "Slack #kestrel", "KES-1: Kestrel checkout redesign", "Kestrel vendor quote"]
    assert titles(conn, who, "erin") == ["KES-1: Kestrel checkout redesign", "Kestrel vendor quote"]      # no private PR, chat or budget
    assert titles(conn, who, "carol") == ["KES-1: Kestrel checkout redesign", "Kestrel budget", "Kestrel vendor quote"]
    assert titles(conn, who, "admin") == titles(conn, who, "erin")                                         # being an admin opens nothing
    first = updates.topic_update(conn, who("alice"), "Kestrel")["items"][2]
    assert (first["status"], first["when"]) == ("In Progress", ago(2, "%Y-%m-%d"))


def test_filler_words_around_the_name_do_not_change_the_answer(conn, who, kestrel):
    plain = titles(conn, who, "alice")
    for said in ("project Kestrel", "the Kestrel project", "Kestrel project status", "latest update on project Kestrel"):
        assert titles(conn, who, "alice", topic=said) == plain, said


def test_nothing_recent_says_so_and_shows_the_newest_older_items(conn, who, kestrel):
    update = updates.topic_update(conn, who("erin"), "Kestrel", days=1)
    assert update["older"] and [i["title"] for i in update["items"]][0] == "KES-1: Kestrel checkout redesign"
    assert "Nothing about Kestrel has changed in the last 1 days" in updates.as_text(update)
    assert "Kestrel plan" in titles(conn, who, "erin", days=365)             # a longer look back reaches the kickoff plan
    assert updates.topic_update(conn, who("erin"), "Zzyzx")["items"] == []


def test_asked_in_chat(conn, who, kestrel):
    out = agent.run_turn(conn, who("alice"), [], "What's the latest update on project Kestrel?")
    assert [c["tool"] for c in out.tool_calls] == ["latest_updates"] and out.confident
    assert out.answer.index("payment retries") < out.answer.index("moved to Friday") < out.answer.index("checkout redesign")
    assert "40k" not in out.answer and "Osprey" not in out.answer and "kickoff" not in out.answer
    assert {s["title"] for s in out.sources} >= {"Slack #kestrel", "KES-1: Kestrel checkout redesign"}
    other = agent.run_turn(conn, who("erin"), [], "Where are we with Kestrel this week?")
    assert "checkout redesign" in other.answer
    for private in ("payment retries", "moved to Friday", "40k"):
        assert private not in other.answer
    # Nothing to report at all: the ordinary "could not find it" path answers, not an empty update.
    none = agent.run_turn(conn, who("erin"), [], "What's the latest on project Zzyzx?")
    assert "latest_updates" not in [c["tool"] for c in none.tool_calls]
    # Another company's assistant is never given these tools.
    partner = dataclasses.replace(who("alice"), partner_id=1)
    assert [t["name"] for t in agent._tools_for(partner, [], True)] == ["search_knowledge", "read_document"]
    assert {"latest_updates", "my_work"} <= {t["name"] for t in agent._tools_for(who("erin"), [], False)}


@pytest.mark.parametrize("message, expected", [
    ("What's the latest update on project Kestrel?", ("Kestrel", None)),
    ("status of the Acme renewal this week", ("Acme renewal", 7)),
    ("Catch me up on the payments migration please", ("payments migration", None)),
    ("any news about Q1 hiring in the last 10 days?", ("Q1 hiring", 10)),
    ("Where are we with the SOC 2 audit?", ("SOC 2 audit", None)),
    ("give me a status update for my team", None),
    ("How many PTO days do I get?", None),
    ("What is the on-call process for a fleet-controller outage?", None),
])
def test_recognising_the_question(message, expected):
    assert updates.asked(message) == expected


def test_my_own_work_and_what_a_manager_sees_beyond_tickets(conn, who, kestrel):
    mine = agent.run_turn(conn, who("alice"), [], "What am I working on?")
    assert [c["tool"] for c in mine.tool_calls] == ["my_work"]
    assert "In progress: KES-1" in mine.answer and "Wrote or opened: shop#12" in mine.answer and "Kestrel vendor quote" in mine.answer
    assert "Kestrel" not in agent.run_turn(conn, who("erin"), [], "what's on my plate?").answer   # hers, not Alice's
    team = reporting.team_update(conn, who("bob"))["people"][0]                                     # Bob is Alice's manager
    assert "Kestrel vendor quote" in [i["title"] for i in team["wrote"]]                            # an email she sent, not a ticket
    assert "shop#12: Kestrel payment retries (PR)" not in [i["title"] for i in reporting.everything(team)]  # he cannot open that repository
    assert team["hidden"] >= 1
    with pytest.raises(reporting.ReportingError):
        reporting.my_work(conn, dataclasses.replace(who("alice"), partner_id=1))


def test_when_something_last_changed():
    doc = lambda **k: ExternalDoc(**{"external_id": "x:1", "title": "t", "url": "", "acl": [], "version": "abc", "load_body": lambda: "", **k})
    assert changed_when(doc(updated="2026-12-01 10:30:00")) == "2026-12-01T10:30:00"
    assert changed_when(doc(version="2026-11-30T08:00:00.000Z")) == "2026-11-30T08:00:00"
    assert changed_when(doc(external_id="slack:C1:2026-12-02", version="9f8e7d")) == "2026-12-02"
    assert changed_when(doc()) == ""


def test_a_change_at_the_source_moves_the_item_to_the_top(conn, who, kestrel):
    assert titles(conn, who, "erin")[0] == "KES-1: Kestrel checkout redesign"
    _, quote = item("email", "quote", "Kestrel vendor quote", "The vendor quote for Kestrel hosting was revised down.", EVERYONE,
                    updated=ago(0, "%Y-%m-%dT10:00:00Z"), version="v2", authors=(ALICE,))
    apply_sync(conn, "upd-email", [quote], SyncStats())
    update = updates.topic_update(conn, who("erin"), "Kestrel")
    assert [i["title"] for i in update["items"]][0] == "Kestrel vendor quote" and "revised down" in update["items"][0]["text"]
