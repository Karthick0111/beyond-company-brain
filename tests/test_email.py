"""Email: only named mailboxes; a message is found by the people on it, plus whoever the admin declared for that mailbox."""
import base64
import dataclasses
from datetime import datetime, timezone

import httpx
import pytest

from app import config, knowledge
from app.connectors import email as mail
from app.connectors.base import SyncStats, apply_sync
from tests.test_connectors import can_find, forbidden

NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)
PEOPLE = ["alice", "bob", "carol", "dave", "erin", "admin"]
BOXES = "it-help@acme.test=team:engineering; announce@acme.test=everyone; Dave@acme.test; quiet@acme.test"


def msg(mid, text, frm, to=(), cc=(), sensitivity="normal"):
    return {"id": mid, "subject": "Subject " + mid, "from": frm, "to": list(to), "cc": list(cc), "date": "2026-12-01T09:00:00", "sensitivity": sensitivity, "text": text}


class FakeMail:
    def __init__(self):
        self.boxes = {
            "it-help@acme.test": [
                msg("h1", "possum-vpn my VPN is stuck", "erin@acme.test", ["it-help@acme.test"]),
                msg("h2", "possum-reply try reinstalling", "it-help@acme.test", ["erin@acme.test"], ["bob@acme.test"]),
                msg("h3", "possum-outside invoice attached", "vendor@other.test", ["it-help@acme.test", "all-staff@acme.test"]),
                msg("h4", "possum-private my medical leave", "carol@acme.test", ["it-help@acme.test"], sensitivity="private"),
            ],
            "announce@acme.test": [msg("a1", "possum-allhands Friday at 3", "dave@acme.test", ["all-staff@acme.test"])],
            "dave@acme.test": [
                msg("d1", "possum-board draft numbers", "dave@acme.test", ["carol@acme.test"]),
                msg("d2", "possum-list via a distribution list", "news@other.test", ["all-staff@acme.test"]),
            ],
            "quiet@acme.test": [msg("q1", "possum-nobody external only", "x@other.test", ["quiet@acme.test"]),
                                msg("q2", "possum-somebody", "x@other.test", ["quiet@acme.test"], ["alice@acme.test"])],
            "secret@acme.test": [msg("s1", "possum-unlisted", "dave@acme.test", ["alice@acme.test"])],
        }
        self.asked, self.reads, self.fail = [], 0, {}

    def messages(self, mailbox, since):
        self.asked.append((mailbox, since))
        if mailbox in self.fail:
            raise self.fail[mailbox]
        yield from self.boxes.get(mailbox, [])

    def body(self, mailbox, message_id):
        self.reads += 1
        return next(m["text"] for m in self.boxes[mailbox] if m["id"] == message_id)


@pytest.fixture()
def box(conn, monkeypatch):
    api = FakeMail()
    api.configure = lambda **c: monkeypatch.setattr(mail, "settings", dataclasses.replace(config.settings, **{"email_mailboxes": BOXES, **c}))
    api.configure()
    yield api
    for row in conn.execute("SELECT id FROM documents WHERE connector = 'email'").fetchall():
        knowledge.delete_document(conn, row["id"])
    conn.execute("DELETE FROM connector_skips")
    conn.commit()


def sync(conn, api):
    stats = SyncStats()
    teams = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM teams")}
    roles = {r["name"].lower(): r["name"] for r in conn.execute("SELECT name FROM roles")}
    emails = [r["email"] for r in conn.execute("SELECT email FROM users WHERE active = 1")]
    apply_sync(conn, mail.NAME, mail.collect(api, stats, teams, roles, emails, now=NOW), stats)
    return stats


def readers(conn, who, term):
    return {u for u in PEOPLE if can_find(conn, who, u, term)}


def test_a_message_is_found_by_the_people_on_it_and_the_declared_audience(conn, who, box):
    stats = sync(conn, box)
    notes = " | ".join(stats.notes)
    assert readers(conn, who, "possum-vpn") == {"erin", "alice"}             # Erin wrote it; Alice is in the team declared for the help mailbox
    assert readers(conn, who, "possum-reply") == {"erin", "bob", "alice"}    # To and Cc
    assert readers(conn, who, "possum-outside") == {"alice"}                 # an outside sender and a list: only the declared team
    assert readers(conn, who, "possum-private") == set() and "1 message(s) marked private" in notes
    assert readers(conn, who, "possum-allhands") == set(PEOPLE)              # declared for everyone
    assert readers(conn, who, "possum-board") == {"dave", "carol"}           # a personal mailbox: its owner and the people on the message
    assert readers(conn, who, "possum-list") == {"dave"}                     # arrived through a list: still in Dave's mailbox, and only his
    assert readers(conn, who, "possum-nobody") == set() and "1 message(s) were not indexed because nobody" in notes
    assert readers(conn, who, "possum-somebody") == {"alice"}
    assert readers(conn, who, "possum-unlisted") == set()                    # a mailbox nobody named is never asked for
    assert sorted(m for m, _ in box.asked) == ["announce@acme.test", "dave@acme.test", "it-help@acme.test", "quiet@acme.test"]
    assert box.asked[0][1] == datetime(2026, 9, 18, tzinfo=timezone.utc)     # 90 days back
    hit = knowledge.search(conn, who("erin"), "possum-reply")[0]
    assert hit["title"] == "Subject h2" and hit["connector"] == "email" and hit["url"] == ""
    text = mail.message_text(box.boxes["it-help@acme.test"][1], "possum-reply try reinstalling")
    assert text.startswith("From: it-help@acme.test\nTo: erin@acme.test\nCc: bob@acme.test\nDate: 2026-12-01 09:00:00\n\npossum-reply")


def test_a_misread_audience_or_a_lost_mailbox_never_widens(conn, who, box):
    sync(conn, box)
    reads = box.reads
    box.configure(email_mailboxes="it-help@acme.test=team:nosuchteam,everyone; announce@acme.test=evryone; dave@acme.test; not-an-address=everyone")
    stats = sync(conn, box)
    assert readers(conn, who, "possum-vpn") == set() and readers(conn, who, "possum-allhands") == set()   # half-understood: the mailbox is dropped, not opened
    assert readers(conn, who, "possum-board") == {"dave", "carol"} and box.reads == reads                 # unchanged mail is not downloaded again
    assert sum("did not understand" in n for n in stats.notes) == 2 and any("not a mailbox address" in n for n in stats.notes)
    box.configure()
    box.fail["dave@acme.test"] = forbidden()                                 # access to one mailbox was withdrawn: its mail goes, the rest stays
    stats = sync(conn, box)
    assert readers(conn, who, "possum-board") == set() and readers(conn, who, "possum-vpn") == {"erin", "alice"}
    assert any("dave@acme.test could not be read (403)" in n for n in stats.notes)
    box.fail["dave@acme.test"] = httpx.HTTPStatusError("503", request=httpx.Request("GET", "https://x"), response=httpx.Response(503))
    with pytest.raises(httpx.HTTPStatusError):                              # a passing fault fails the whole sync, so nothing is removed
        sync(conn, box)
    assert readers(conn, who, "possum-vpn") == {"erin", "alice"}


def test_changes_apply_on_resync(conn, who, box):
    sync(conn, box)
    box.boxes["it-help@acme.test"] = box.boxes["it-help@acme.test"][1:]      # the first message was deleted from the mailbox
    box.configure(email_mailboxes="it-help@acme.test; announce@acme.test=role:executive", email_max_messages=1)
    stats = sync(conn, box)
    assert readers(conn, who, "possum-vpn") == set()
    assert readers(conn, who, "possum-reply") == {"erin", "bob"}             # the team audience was withdrawn
    assert readers(conn, who, "possum-outside") == set()                     # over the per-mailbox limit (and nobody on it anyway)
    assert readers(conn, who, "possum-allhands") == {"dave"}                 # sender, who is also the only executive
    assert readers(conn, who, "possum-board") == set()                       # Dave's mailbox is no longer named


def test_microsoft_and_gmail_messages_are_read_the_same_way():
    g = mail.graph_message({"id": "m1", "subject": None, "from": {"emailAddress": {"address": "Erin@Acme.test", "name": "Erin"}},
                            "toRecipients": [{"emailAddress": {"address": "IT-Help@acme.test"}}], "ccRecipients": [], "sentDateTime": "2026-12-01T09:00:00Z",
                            "sensitivity": "Private"})
    assert g == {"id": "m1", "subject": "", "from": "erin@acme.test", "to": ["it-help@acme.test"], "cc": [], "date": "2026-12-01T09:00:00", "sensitivity": "private"}
    headers = [{"name": "From", "value": '"Walsh, Erin" <Erin@acme.test>'}, {"name": "To", "value": "IT Help <it-help@acme.test>, bob@acme.test"},
               {"name": "CC", "value": "undisclosed-recipients:;"}, {"name": "Subject", "value": "Hi"}, {"name": "Sensitivity", "value": "Company-Confidential"}]
    m = mail.gmail_message({"id": "g1", "labelIds": ["INBOX"], "internalDate": "1796115600000", "payload": {"headers": headers}})
    assert m["from"] == "erin@acme.test" and m["to"] == ["it-help@acme.test", "bob@acme.test"] and m["cc"] == [] and m["subject"] == "Hi"
    assert m["sensitivity"] in mail.PRIVATE and m["date"].startswith("2026-12-")
    for label in ("DRAFT", "SPAM", "TRASH", "CHAT"):
        assert mail.gmail_message({"id": "g2", "labelIds": ["INBOX", label], "payload": {"headers": headers}}) is None
    b64 = lambda s: base64.urlsafe_b64encode(s.encode()).decode().rstrip("=")  # noqa: E731
    payload = {"mimeType": "multipart/mixed", "parts": [
        {"mimeType": "multipart/alternative", "parts": [{"mimeType": "text/html", "body": {"data": b64("<p>html <b>part</b></p>")}},
                                                         {"mimeType": "text/plain", "body": {"data": b64("plain part")}}]},
        {"mimeType": "text/plain", "filename": "secrets.txt", "body": {"data": b64("attachment text")}}]}
    assert mail.gmail_body(payload) == "plain part"
    assert mail.gmail_body({"mimeType": "text/html", "body": {"data": b64("<p>only <b>html</b></p><script>x()</script>")}}) == "only html"
    assert mail.gmail_body({}) == "" and mail.gmail_body({"parts": [payload["parts"][1]]}) == ""   # an attachment is never the body
