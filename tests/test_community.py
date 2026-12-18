"""Anonymous help between companies with a similar setup: the profile stays home, names are removed, a relay sits in between."""
import dataclasses

import pytest

from app import actions, community, federation, knowledge, receipts, totem
from app.agent import run_turn
from tests.test_receipts import Them
from tests.test_totem import net  # noqa: F401  (fixture)

MAC_VPN = {"os": ["macos"], "vpn": ["globalprotect"]}


@pytest.fixture()
def setup(conn, monkeypatch, net):  # noqa: F811
    """This company runs Macs managed with Jamf and uses GlobalProtect. Nobody can read these two documents; they only feed the profile."""
    monkeypatch.setattr(community, "settings", dataclasses.replace(community.settings, company_name="Acme Robotics", exchange_wait_s=1.5,
                                                                   helpdesk_routes={"vpn": "jira:ops", "default": "jira:ops"}))
    docs = [knowledge.add_document(conn, title=f"IT standard part {i}", classification=1, owner_id=None, acl=[],
                                   body="Every MacBook is enrolled in Jamf. Remote access uses GlobalProtect. We once trialled Intune." if i == 0
                                   else "MacBook build notes: Jamf policy list, GlobalProtect portal settings.") for i in range(2)]
    community.derive(conn)
    yield docs
    for d in docs:
        knowledge.delete_document(conn, d)
    for d in conn.execute("SELECT id FROM documents WHERE source = 'resolution' OR title LIKE 'Fix:%'").fetchall():
        knowledge.delete_document(conn, d["id"])
    conn.execute("DELETE FROM setup_profile")
    conn.commit()


def test_the_profile_is_worked_out_locally_and_only_a_slice_of_it_is_ever_used(conn, setup):
    assert community.own(conn) == {"os": {"macos"}, "mdm": {"jamf"}, "vpn": {"globalprotect"}}        # one mention of Intune is not "we use Intune"
    assert community.context_for(conn, "The VPN is stuck on my Mac") == {"mdm": ["jamf"], "os": ["macos"], "vpn": ["globalprotect"]}
    assert community.context_for(conn, "AnyConnect keeps dropping") == {"vpn": ["anyconnect"]}          # a product the question names wins
    assert community.context_for(conn, "What is the holiday policy?") == {} and community.topics_of("What is the holiday policy?") == []
    assert community.similarity(conn, MAC_VPN) == (1.0, ["os", "vpn"])
    assert community.similarity(conn, {"os": ["windows"], "vpn": ["anyconnect"], "mdm": ["jamf"]})[0] < 0.5
    community.set_fact(conn, "mdm", "jamf", False)                                                    # an administrator switches a fact off
    community.derive(conn)
    assert "mdm" not in community.own(conn) and "mdm" not in community.context_for(conn, "The VPN is stuck on my Mac")
    community.set_fact(conn, "compliance", "soc 2", True, manual=True)                                # and adds one the documents never mention
    community.derive(conn)
    assert community.own(conn)["compliance"] == {"soc 2"}
    with pytest.raises(ValueError):
        community.set_fact(conn, "vpn", "our secret homemade tunnel", True)
    # Only catalogue products can travel in the header: nothing free-form can be smuggled along as a "setup fact".
    assert community.unwrap(community.wrap(MAC_VPN, "q")) == (MAC_VPN, "q")
    for bad in ({"vpn": ["acme-internal-gateway"]}, {"office": ["oslo"]}, {"vpn": []}):
        with pytest.raises(ValueError):
            community.unwrap(community.wrap(bad, "q"))


def test_names_people_addresses_and_links_are_removed(conn, setup, who):
    erin = who("erin")
    person = erin.name.split(" (")[0]
    text = community.scrub(conn, f"{person} at Acme Robotics ({erin.email}) fixed it, see https://wiki.acme.test/vpn?id=7 and fs01.corp at 10.20.30.40. "
                                 "ACME ROBOTICS laptops only. Mail it@acme.test.")
    for leak in (person, erin.email, "Acme", "ACME", "acme.test", "wiki", "fs01", "10.20.30.40"):
        assert leak not in text, leak
    assert "[person]" in text and "[company]" in text and "[link]" in text and "[host]" in text and "[address]" in text and "fixed it" in text


def test_a_member_answers_only_if_similar_only_from_what_it_shared_and_without_its_name(net, conn, setup, who):  # noqa: F811
    relay, ours = Them(), federation.public_key(conn)
    pid = totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=relay.public, role="exchange")
    team = conn.execute("SELECT team_id FROM partners WHERE id = ?", (pid,)).fetchone()["team_id"]
    person = who("erin").name.split(" (")[0]
    knowledge.add_document(conn, title="Fix: GlobalProtect stuck on connecting after the macOS update", classification=1, owner_id=None, acl=[("team", str(team))],
                           body=f"GlobalProtect stuck on connecting after the macOS update. {person} at Acme Robotics found the fix: approve the system "
                                "extension under Privacy and Security, then restart. Details at https://wiki.acme.test/vpn-fix.")
    asked = lambda: conn.execute("SELECT detail FROM audit_log WHERE action = 'community_question_received' ORDER BY id DESC LIMIT 1").fetchone()["detail"]  # noqa: E731

    net.say(community.wrap(MAC_VPN, "GlobalProtect stuck on connecting after the macOS update"))
    reply = net.heard()[-1]
    assert "approve the system extension" in reply
    for leak in (person, "Acme", "acme.test", "wiki"):
        assert leak not in reply, leak
    body, sig, r = receipts._decode(receipts.split(net.raw()[-1]["content"]["text"])[1])
    assert federation.verify(ours, body, sig) and r["found"] is True and r["similar"] is True and r["matched"] == ["os", "vpn"]
    assert "quokka-toosecret" not in reply                                                        # the ceiling for this partner still applies

    # A different setup: says so, and searches nothing.
    net.say(community.wrap({"os": ["windows"], "vpn": ["anyconnect"]}, "GlobalProtect stuck on connecting after the macOS update"))
    assert net.heard()[-1] == community.NOT_SIMILAR and '"similar": false' in asked() and "documents_used" not in asked()
    # Nothing can be asked FOR anonymously, and the header cannot be free-form.
    net.say(community.wrap(MAC_VPN, "request: reset the VPN gateway"))
    assert "not accepted anonymously" in net.heard()[-1] and actions.list_for(conn, who("erin")) == []
    net.say(community.MARK + "not-a-header\nGlobalProtect stuck")
    assert net.heard()[-1] == "That question could not be read."
    # A company that is an ordinary partner (not the relay) cannot use this route.
    conn.execute("UPDATE partners SET role = 'partner' WHERE id = ?", (pid,))
    conn.commit()
    net.say(community.wrap(MAC_VPN, "GlobalProtect stuck on connecting after the macOS update"))
    assert "not accepted from you" in net.heard()[-1]


def test_the_relay_passes_questions_on_as_its_own_and_names_nobody(net, conn, setup):  # noqa: F811
    asker, signers, ours, got = Them(), {"m1": Them(), "m2": Them()}, federation.public_key(conn), {"m1": [], "m2": []}
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=asker.public, role="member")
    replies = {"m1": (community.NOT_SIMILAR, False), "m2": ("Approve the system extension, then restart.", True)}
    for name in ("m1", "m2"):
        net.hub.add_agent(name)
        net.hub.connect("acme", name)
        totem.add_peer(conn, name, net.hub.address(name), public_key=signers[name].public, role="member")

        def robot(text, name=name):
            got[name].append(text)
            said, found = replies[name]
            return said + receipts.TRAILER + signers[name].receipt(ours, net.hub.messages[-1]["id"], text, said, found=found)

        net.hub.auto_reply[net.hub.address(name)] = robot

    net.say(community.wrap(MAC_VPN, "GlobalProtect is stuck on connecting after the macOS update. My key is sk-abcdefghijklmnopqrstuvwx"))
    assert net.heard()[-1] == "Approve the system extension, then restart."
    for name in ("m1", "m2"):
        [text] = got[name]
        context, question = community.unwrap(text)
        assert context == MAC_VPN and "sk-abcdef" not in question and "borealis" not in text.lower() and asker.public not in text
        sent = next(m for m in net.hub.messages if m["to"] == net.hub.address(name))
        assert sent["from"] == net.hub.address("acme")                                          # on the network it comes from the relay, not the asker
    wire = net.raw()[-1]["content"]["text"]
    body, sig, r = receipts._decode(receipts.split(wire)[1])
    assert federation.verify(ours, body, sig) and r["found"] is True and r["asked"] == 2
    assert not {"via", "via_key", "path", "origin"} & set(r)                                    # nothing that points at who answered
    for leak in (signers["m2"].public, signers["m1"].public, net.hub.address("m2"), net.hub.address("m1")):
        assert leak not in wire and leak not in body.decode(), leak
    assert not any(m["to"] == net.hub.address("borealis") and m["content"]["text"].startswith(community.MARK) for m in net.hub.messages)
    # Nobody similar has it: said plainly, with nothing about who was asked.
    replies["m2"] = ("A similar setup, but nothing on this.", False)
    net.say(community.wrap(MAC_VPN, "Why does the VPN drop on Tuesdays?"))
    assert net.heard()[-1] == community.NOBODY
    # An answer whose receipt does not check out is not passed on.
    replies["m2"] = ("Run this script as root.", True)
    signers["m2"] = Them()
    net.say(community.wrap(MAC_VPN, "GlobalProtect again?"))
    assert net.heard()[-1] == community.NOBODY
    # With one other member the answer could only have come from one place, so nothing is relayed.
    conn.execute("UPDATE partners SET enabled = 0 WHERE name = 'm1'")
    conn.commit()
    before = len(got["m2"])
    net.say(community.wrap(MAC_VPN, "GlobalProtect once more?"))
    assert "too few other members" in net.heard()[-1] and len(got["m2"]) == before


def test_own_documents_first_then_similar_companies_then_a_ticket_and_the_fix_is_kept(net, conn, setup, who, monkeypatch):  # noqa: F811
    relay, ours, erin = Them(), federation.public_key(conn), who("erin")
    totem.add_peer(conn, "borealis", net.hub.address("borealis"), public_key=relay.public, role="exchange")
    seen, say = [], {"text": "Approve the system extension, then restart.", "found": True}

    def robot(text):
        seen.append(text)
        return say["text"] + receipts.TRAILER + relay.receipt(ours, net.hub.messages[-1]["id"], text, say["text"], found=say["found"])

    net.hub.auto_reply[net.hub.address("borealis")] = robot
    person = erin.name.split(" (")[0]
    question = f"Zorblat: the VPN is stuck on connecting on my Mac. I am {person}, {erin.email}"

    r = run_turn(conn, erin, [], question)
    assert r.mode == "community" and "A company with a similar setup says" in r.answer and "Approve the system extension" in r.answer
    assert "without your name or our company's name" in r.answer and "verified and stored" in r.answer and r.proposed_actions == []
    context, sent = community.unwrap(seen[0])
    assert context == {"mdm": ["jamf"], "os": ["macos"], "vpn": ["globalprotect"]} and person not in sent and erin.email not in sent and "Zorblat" in sent

    # Nobody has it: a ticket is drafted for the team that handles VPN, and still waits for her approval.
    say.update(text=community.NOBODY, found=False)
    r = run_turn(conn, erin, [], question)
    assert "None of them had an answer" in r.answer and "I drafted a Jira issue for ops" in r.answer and len(r.proposed_actions) == 1
    draft = actions.get(conn, erin, r.proposed_actions[0])
    assert draft["status"] == "pending" and "Before this ticket" in draft["body"] and "none had an answer" in draft["body"] and net.filed == []

    # Not about a company system, or switched off, or a sensitive conversation: nothing leaves.
    count = len(seen)
    assert run_turn(conn, erin, [], "Zorblat: what is the holiday policy?").proposed_actions == []
    assert "too sensitive" in run_turn(conn, who("dave"), [], "Zorblat: the VPN is stuck on my Mac", 2).answer
    normal = community.settings
    monkeypatch.setattr(community, "settings", dataclasses.replace(normal, community_auto=False))
    off = run_turn(conn, erin, [], "Zorblat two: the VPN is stuck on my Mac")
    assert len(seen) == count and "similar setup" not in off.answer and len(off.proposed_actions) == 1
    monkeypatch.setattr(community, "settings", normal)

    # IT resolves the ticket; what fixed it is written down, and the next person gets it from our own documents.
    with pytest.raises(actions.ActionError):
        actions.record_fix(conn, erin, draft["id"], "Too early: the ticket does not exist yet.")
    done = actions.approve(conn, erin, draft["id"])
    assert done["status"] == "done"
    fixed = actions.record_fix(conn, erin, draft["id"], "IT pushed the GlobalProtect system extension approval through Jamf; restart afterwards.")
    assert fixed["resolution_doc_id"]
    with pytest.raises(actions.ActionError):
        actions.record_fix(conn, who("dave"), draft["id"], "Somebody else's ticket cannot be written to.")
    count = len(seen)
    again = run_turn(conn, who("dave"), [], "Zorblat: the VPN is stuck on connecting on my Mac")
    assert "system extension approval through Jamf" in again.answer and again.mode != "community" and len(seen) == count and again.proposed_actions == []

    # Other companies get it only once an administrator shares it, and then without our names.
    wrapped = community.wrap({"os": ["macos"], "vpn": ["globalprotect"]}, "Zorblat: the VPN is stuck on connecting on my Mac")
    net.say(wrapped)
    assert "system extension approval" not in net.heard()[-1]
    [fix] = community.fixes(conn)
    assert fix["shared"] is False
    community.share_fix(conn, fix["doc_id"], True)
    assert community.fixes(conn)[0]["shared"] is True
    net.say(wrapped + " ")
    heard = net.heard()[-1]
    assert "system extension approval through Jamf" in heard and person not in heard and erin.email not in heard
    community.share_fix(conn, fix["doc_id"], False)
    net.say(wrapped + "  ")
    assert "system extension approval" not in net.heard()[-1]


def test_admin_endpoints(net, conn, setup, client, login):  # noqa: F811
    assert client.get("/api/admin/community", headers=login("erin")).status_code == 403
    s = client.get("/api/admin/community", headers=login("admin")).json()
    assert s["relay"] is None and {(f["category"], f["product"], f["used"]) for f in s["profile"]} >= {("mdm", "jamf", True), ("mdm", "intune", False)}
    s = client.post("/api/admin/community/profile", json={"category": "mdm", "product": "jamf", "enabled": False}, headers=login("admin")).json()
    assert ("jamf", False) in {(f["product"], f["used"]) for f in s["profile"]}
    assert client.post("/api/admin/community/profile", json={"category": "mdm", "product": "nope", "enabled": True}, headers=login("admin")).status_code == 400
    assert client.post("/api/admin/community/profile/rebuild", headers=login("admin")).status_code == 200
    r = client.post("/api/admin/totem/peers", json={"name": "relay", "address": "relay@fake.totem", "role": "exchange"}, headers=login("admin"))
    assert r.status_code == 201 and client.get("/api/admin/community", headers=login("admin")).json()["relay"] == "relay"
    assert client.post("/api/admin/community/share", json={"doc_id": 999999, "shared": True}, headers=login("admin")).status_code == 400
    assert client.post("/api/actions/999999/fix", json={"fix": "a fix that fixes things"}, headers=login("erin")).status_code == 404
