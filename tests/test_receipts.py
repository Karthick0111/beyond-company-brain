"""Signed receipts. The instance under test is "acme"; the test plays "borealis" with its own key."""
import base64
import copy
import json
import time

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app import actions, federation, receipts, totem
from app.agent import run_turn
from tests.test_totem import net  # noqa: F401  (the stand-in network fixture)


class Them:
    """The other company's signing identity."""

    def __init__(self):
        self.key = Ed25519PrivateKey.generate()
        self.public = base64.b64encode(self.key.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode()
        self.seq, self.prev, self.held = 0, "", []

    def sign(self, body: bytes) -> str:
        return base64.b64encode(self.key.sign(body)).decode()

    def receipt(self, acme_key, exchange, question, answer, **over) -> str:
        self.seq += 1
        body = receipts.canon({"v": 1, "kind": "answer", "issuer_key": self.public, "counterparty_key": acme_key, "seq": self.seq, "prev": self.prev,
                               "exchange": exchange, "question_sha256": receipts.digest(question), "answer_sha256": receipts.digest(answer),
                               "outcome": "", "reference": "", "issued_at": int(time.time()), **over})
        self.prev = receipts._id(body)
        return receipts._encode(body, self.sign(body))

    def ack(self, token: str) -> str:
        body, signature, _ = receipts._decode(token)
        ack = receipts.canon({"v": 1, "kind": "ack", "receipt": receipts._id(body), "signer_key": self.public, "at": int(time.time())})
        self.held.append({"id": receipts._id(body), "body": body.decode(), "signature": signature, "counter_body": ack.decode(), "counter_signature": self.sign(ack)})
        return receipts.ACK_PREFIX + receipts._encode(ack, self.sign(ack))

    def bundle(self, acme_key) -> dict:
        return {"format": "company-brain-receipts-1", "our_key": self.public, "partner": "acme", "partner_key": acme_key, "issued": [], "received": list(self.held)}


def partner(conn):
    return conn.execute("SELECT * FROM partners WHERE name = 'borealis'").fetchone()


def test_every_answer_and_decision_is_signed_numbered_and_acknowledged(net, conn, who, client, login):
    them, ours = Them(), federation.public_key(conn)
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), contact_email="erin@acme.test", public_key=them.public)
    net.hub.fail_replies = 1                                         # the reply has to be sent twice; it must still be ONE receipt
    net.say("quokka lead times")
    totem.poll_once(conn)
    net.say("request: Ship 40 actuators")
    draft = actions.list_for(conn, who("erin"))[0]
    actions.cancel(conn, who("erin"), draft["id"])
    tokens = [receipts.split(m["content"]["text"])[1] for m in net.raw()]
    bodies = [receipts._decode(t) for t in tokens]
    assert [b[2]["kind"] for b in bodies] == ["answer", "request_received", "request_decided"]
    assert [b[2]["seq"] for b in bodies] == [1, 2, 3] and bodies[1][2]["prev"] == receipts._id(bodies[0][0])
    assert all(federation.verify(ours, body, sig) and r["counterparty_key"] == them.public for body, sig, r in bodies)
    assert bodies[2][2]["outcome"] == "cancelled" and bodies[2][2]["reference"] == f"R{draft['id']}"
    # Hashes, not content: the text proves itself against the receipt, and a different text does not.
    assert "six weeks" not in bodies[0][0].decode()
    assert receipts.proves(bodies[0][0].decode(), question="quokka lead times", answer=net.heard()[0])
    assert not receipts.proves(bodies[0][0].decode(), answer=net.heard()[0].replace("six", "two"))
    # The partner acknowledges two of them; a forged acknowledgement is refused.
    for token in tokens[:2]:
        net.them["borealis"].post("/messages", json={"to": net.hub.address("acme"), "content": {"type": "text", "text": them.ack(token)}})
    forged = Them().ack(tokens[2])
    net.them["borealis"].post("/messages", json={"to": net.hub.address("acme"), "content": {"type": "text", "text": forged}})
    before = len(net.raw())
    totem.poll_once(conn)
    assert len(net.raw()) == before                                  # acknowledgements are stored, never answered
    assert receipts.counts(conn, partner(conn)["id"]) == {"issued": 3, "acknowledged": 2, "received": 0}

    mine = client.get("/api/admin/receipts", params={"partner": "borealis"}, headers=login("admin")).json()
    assert client.get("/api/admin/receipts", params={"partner": "borealis"}, headers=login("erin")).status_code == 403
    result = receipts.check(mine, them.bundle(ours))
    assert result["ok"] and result["counts"] == {"issued": 3, "acknowledged": 2, "received": 0} and len(result["notes"]) == 1
    via_api = client.post("/api/admin/receipts/check", json={"partner": "borealis", "theirs": them.bundle(ours)}, headers=login("admin")).json()
    assert via_api["ok"]

    # Tampering, each caught by the checker with no access to either database:
    edited = copy.deepcopy(mine)
    edited["issued"][0]["body"] = edited["issued"][0]["body"].replace('"outcome":""', '"outcome":"done"')
    assert any("do not check out" in p for p in receipts.check(edited)["problems"])
    dropped = copy.deepcopy(mine)
    del dropped["issued"][1]                                         # we quietly delete a receipt from our own history
    assert any("missing or was changed" in p for p in receipts.check(dropped)["problems"])
    assert any("no longer contain" in p for p in receipts.check(dropped, them.bundle(ours))["problems"])   # and they still hold it
    truncated = copy.deepcopy(mine)
    del truncated["issued"][1:]                                      # cutting off the end leaves no gap, but their copy shows it
    assert receipts.check(truncated)["ok"] and not receipts.check(truncated, them.bundle(ours))["ok"]
    theirs_dropped = them.bundle(ours)
    del theirs_dropped["received"][0]                                # they deny ever getting an answer they acknowledged
    assert any("acknowledged receipt" in p for p in receipts.check(mine, theirs_dropped)["problems"])
    assert not receipts.check(mine, Them().bundle(ours))["ok"]       # somebody else's file


def test_a_partners_receipt_is_checked_before_it_is_trusted(net, conn, who):
    them, ours = Them(), federation.public_key(conn)
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=them.public)
    answer = "Lead time is 6 weeks."

    def replying(make):
        net.hub.auto_reply[net.hub.address("borealis")] = lambda text: make(net.hub.messages[-1]["id"], text)

    replying(lambda mid, q: answer + receipts.TRAILER + them.receipt(ours, mid, q, answer))
    shown = run_turn(conn, who("erin"), [], "@borealis What is the lead time?").answer
    assert "6 weeks" in shown and "Signed receipt from borealis: verified and stored." in shown and "--signed-receipt--" not in shown
    held = conn.execute("SELECT * FROM receipts WHERE role = 'received'").fetchall()
    assert len(held) == 1 and federation.verify(ours, held[0]["counter_body"].encode(), held[0]["counter_signature"])
    ack = [m["content"]["text"] for m in net.raw() if m["content"]["text"].startswith(receipts.ACK_PREFIX)]
    body, sig, parsed = receipts._decode(ack[0][len(receipts.ACK_PREFIX):])
    assert len(ack) == 1 and federation.verify(ours, body, sig) and parsed["receipt"] == held[0]["id"]   # they can prove we got it

    cases = {
        "not the one that arrived": lambda mid, q: "Lead time is 2 weeks." + receipts.TRAILER + them.receipt(ours, mid, q, answer),   # text changed on the way
        "not the one we sent": lambda mid, q: answer + receipts.TRAILER + them.receipt(ours, mid, "a different question", answer),
        "different message": lambda mid, q: answer + receipts.TRAILER + them.receipt(ours, "msg_other", q, answer),              # replayed from another exchange
        "not signed by them": lambda mid, q: answer + receipts.TRAILER + Them().receipt(ours, mid, q, answer),
        "not a receipt made out to us": lambda mid, q: answer + receipts.TRAILER + them.receipt("c29tZW9uZSBlbHNl", mid, q, answer),
        "could not be read": lambda mid, q: answer + receipts.TRAILER + "garbage",
    }
    for why, make in cases.items():
        replying(make)
        shown = run_turn(conn, who("erin"), [], "@borealis What is the lead time?").answer
        assert "did not check out" in shown and why in shown, why
    assert conn.execute("SELECT COUNT(*) AS n FROM receipts WHERE role = 'received'").fetchone()["n"] == 1   # none of those was stored
    # With no key on file for them, a receipt is neither trusted nor reported as bad.
    conn.execute("UPDATE partners SET public_key = '' WHERE name = 'borealis'")
    conn.commit()
    replying(lambda mid, q: answer + receipts.TRAILER + them.receipt(ours, mid, q, answer))
    shown = run_turn(conn, who("erin"), [], "@borealis What is the lead time?").answer
    assert "6 weeks" in shown and "receipt" not in shown.lower() and "--signed" not in shown
    try:
        totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key="not-a-key")
        assert False
    except ValueError:
        pass


# ---------------------------------------------------------------- forwarding (three companies)

def forwarded(them_key, origin="origin-0001", path=None, question="quokka lead times"):
    return totem._wrap(origin, path or ["key-of-the-first-asker", them_key], question)


def test_an_unanswered_question_is_passed_on_only_where_allowed_and_comes_back_signed(net, conn, who):
    """Acme is the company in the middle: borealis asks, cirrus (played by the network) knows."""
    asker, source, ours = Them(), Them(), federation.public_key(conn)
    net.hub.add_agent("cirrus")
    net.hub.connect("acme", "cirrus")
    totem.add_peer(conn, "cirrus", net.hub.address("cirrus"), public_key=source.public)
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=asker.public)
    fact = "Alloy 7 is short until March."
    seen = []

    def cirrus(text, found=True, signer=source):
        seen.append(text)
        return fact + receipts.TRAILER + signer.receipt(ours, net.hub.messages[-1]["id"], text, fact, found=found)

    net.hub.auto_reply[net.hub.address("cirrus")] = cirrus
    net.say("zebra alloy shortage?")                                 # no rule yet: nothing is passed on
    assert seen == [] and "couldn't find" in net.heard()[-1]
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=asker.public, forward_to=["cirrus"])
    net.say("quokka lead times")                                     # we can answer this ourselves: not passed on
    assert seen == [] and "six weeks" in net.heard()[-1]

    net.say("zebra alloy shortage? my key is sk-abcdefghijklmnopqrstuvwx")
    meta, question = totem._unwrap(seen[0])
    assert meta["path"] == [asker.public, ours] and "sk-abcdef" not in question      # the path names both companies; secrets stay behind
    reply = net.heard()[-1]
    assert "passed to cirrus" in reply and "> " + fact in reply and "cirrus's statement" in reply
    body, sig, r = receipts._decode(receipts.split(net.raw()[-1]["content"]["text"])[1])
    upstream = conn.execute("SELECT id FROM receipts WHERE role = 'received'").fetchone()["id"]
    assert federation.verify(ours, body, sig) and r["via"] == upstream and r["via_key"] == source.public and r["origin"] == meta["origin"]
    assert receipts.check(receipts.bundle(conn, conn.execute("SELECT * FROM partners WHERE name = 'cirrus'").fetchone()))["ok"]

    # Not passed on to the asker when the source found nothing, signed nothing, or signed with the wrong key.
    for bad in (lambda t: cirrus(t, found=False), lambda t: fact, lambda t: cirrus(t, signer=Them())):
        net.hub.auto_reply[net.hub.address("cirrus")] = bad
        net.say("zebra alloy shortage again?")
        assert "couldn't find" in net.heard()[-1] and fact not in net.heard()[-1]
    # A question that has already been through cirrus is never sent back to it, and a full path stops here.
    net.hub.auto_reply[net.hub.address("cirrus")] = cirrus
    conn.execute("UPDATE partners SET onward_max_classification = 1 WHERE name = 'borealis'")
    conn.commit()
    count = len(seen)
    net.say(totem._wrap("origin-ring-1", [source.public, asker.public], "zebra alloy shortage?"))
    net.say(totem._wrap("origin-long-1", ["key-of-someone", asker.public], "zebra alloy shortage?"))
    assert len(seen) == count and all("couldn't find" in x for x in net.heard()[-2:])
    try:
        totem.add_peer(conn, "borealis", net.hub.address("borealis"), forward_to=["nobody-we-know"])
        assert False
    except ValueError:
        pass


def test_a_forwarded_question_gets_less_than_a_direct_one_and_cannot_loop(net, conn, who):
    """Acme is the last company: borealis forwards somebody else's question to it."""
    them, ours = Them(), federation.public_key(conn)
    pid = totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=them.public)
    team = conn.execute("SELECT team_id FROM partners WHERE id = ?", (pid,)).fetchone()["team_id"]
    from app import knowledge
    doc = knowledge.add_document(conn, title="Public notice: quokka season", body="quokka-public: the season opens in May.",
                                 classification=0, owner_id=None, acl=[("team", str(team))])
    try:
        net.say(forwarded(them.public))
        assert net.heard()[-1].startswith("Forwarded questions are not accepted")          # off unless switched on for this partner
        totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=them.public, onward_max_classification=0)
        net.say(forwarded(them.public, origin="origin-0002", question="quokka season opens"))
        reply = net.heard()[-1]
        assert "season opens in May" in reply and "six weeks" not in reply                 # Public only; the Internal document stays with borealis
        r = receipts._decode(receipts.split(net.raw()[-1]["content"]["text"])[1])[2]
        assert r["origin"] == "origin-0002" and r["path"] == ["key-of-the-first-asker", them.public] and r["found"] is True
        net.say("quokka lead times")
        assert "six weeks" in net.heard()[-1]                                              # asked directly, borealis still gets it
        refusals = {
            "already received": forwarded(them.public, origin="origin-0002"),              # same question by another route
            "through this one already": forwarded(them.public, origin="origin-0003", path=[ours, them.public]),
            "too many companies": forwarded(them.public, origin="origin-0004", path=["a-key", "b-key", them.public]),
            "too many companies, or": forwarded(them.public, origin="origin-0005", path=["a-key", "not-the-sender"]),   # path does not end at the sender
            "Requests cannot be forwarded": forwarded(them.public, origin="origin-0006", question="request: ship 40 actuators"),
            "could not be read": totem.FORWARD_MARK + "garbage\nquokka lead times",
        }
        for expect, text in refusals.items():
            net.say(text)
            assert expect in net.heard()[-1] and "season opens" not in net.heard()[-1], expect
        assert actions.list_for(conn, who("erin")) == []
    finally:
        knowledge.delete_document(conn, doc)
        conn.execute("DELETE FROM partner_forwards")
        conn.commit()
