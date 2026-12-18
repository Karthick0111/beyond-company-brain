"""Three companies, and a question that travels through one of them.

    uv run python -m twoco.three_demo

Acme Robotics buys from Borealis Parts; Borealis buys raw material from Cirrus Metals. Acme
and Cirrus have no relationship and are not connected. Each is a separate Company Brain with
its own rules, joined through a stand-in for the Totem network."""
import json
import os
import secrets
import subprocess
import sys
import time

from app import receipts

from . import ROOT, SHARED_WITH_ACME, Company

PORT = 8804
CIRRUS_SHARED_WITH_BOREALIS = [
    ("Alloy 7 Supply Notice", 0, "Public supply notice: Alloy 7 is in short supply until March after the Narvik smelter outage. Deliveries are running 4 weeks late."),
    ("Borealis Contract Pricing", 1, "Borealis Parts contract pricing: Alloy 7 at 12.40 dollars per kilogram, minimum order 5 tonnes, net 45 terms."),
]


def main() -> None:
    names = ("acme", "borealis", "cirrus")
    keys = {n: "tn_test_" + secrets.token_hex(12) for n in names}
    hub = subprocess.Popen([sys.executable, "-m", "twoco.fake_totem", "--port", str(PORT), "--connect", "acme:borealis", "--connect", "borealis:cirrus",
                            *[x for n, k in keys.items() for x in ("--agent", f"{n}:{k}")]], cwd=ROOT)
    password = os.environ.get("CB_DEMO_PASSWORD") or secrets.token_urlsafe(12)
    common = {"CB_TOTEM_BASE_URL": f"http://127.0.0.1:{PORT}", "CB_TOTEM_POLL_SECONDS": "0.3", "CB_FEDERATION_NAME": "", "CB_LLM": "off"}
    co = {n: Company(n, 8801 + i, n, password, {**common, "CB_TOTEM_API_KEY": keys[n]}) for i, n in enumerate(names)}
    acme, borealis, cirrus = co["acme"], co["borealis"], co["cirrus"]
    admin = {n: f"admin@{n}.test" for n in names}
    try:
        for c in co.values():
            c.wait()
        key = {n: co[n].get("/api/admin/totem", admin[n])["receipt_key"] for n in names}

        def peer(at, name, **kw):
            co[at].post("/api/admin/totem/peers", admin[at], {"name": name, "address": f"{name}@fake.totem", "public_key": key[name], **kw})

        peer("acme", "borealis")
        peer("borealis", "cirrus")
        peer("borealis", "acme", forward_to=["cirrus"])           # Borealis: Acme's unanswered questions may go to Cirrus
        peer("cirrus", "borealis", onward_max_classification=0)   # Cirrus: questions Borealis forwards get Public material only
        for title, classification, body in SHARED_WITH_ACME[:3]:
            borealis.post("/api/documents", admin["borealis"], {"title": title, "body": body, "classification": classification,
                                                               "acl": [{"kind": "team", "ref": "partner:acme"}]})
        for title, classification, body in CIRRUS_SHARED_WITH_BOREALIS:
            cirrus.post("/api/documents", admin["cirrus"], {"title": title, "body": body, "classification": classification,
                                                           "acl": [{"kind": "team", "ref": "partner:borealis"}]})

        def ask(company, who, text, label):
            r = company.post("/api/chat", who, {"message": text})
            lines = [x for x in r["answer"].splitlines() if x.strip() and "passages from documents" not in x and not x.startswith("> **")]
            print(f"{label}: {text}\n   " + "\n   ".join(lines[:9]) + "\n" + "-" * 78)
            return r["answer"]

        a1 = ask(acme, "erin@acme.test", "@borealis Is Alloy 7 in short supply?", "Erin (Acme) asks Borealis")
        a2 = ask(acme, "erin@acme.test", "@borealis What contract price does Borealis pay per kilogram of Alloy 7?", "Erin (Acme) asks Borealis")
        a3 = ask(borealis, "nora@borealis.test", "@cirrus What contract price does Borealis pay per kilogram of Alloy 7?", "Nora (Borealis) asks Cirrus directly")
        a4 = ask(acme, "erin@acme.test", "@borealis What is the standard lead time for the A-200 actuator?", "Erin (Acme) asks Borealis")
        a5 = ask(acme, "erin@acme.test", "@cirrus Is Alloy 7 in short supply?", "Erin (Acme) tries Cirrus directly")
        time.sleep(1.5)
        ok = {
            "the supply notice reached Acme through Borealis, attributed to Cirrus": "short supply until March" in a1 and "cirrus's statement" in a1,
            "Cirrus's price for Borealis did NOT reach Acme": "12.40" not in a1 + a2 + a4 + a5,
            "Borealis itself can still get its price from Cirrus": "12.40" in a3,
            "Borealis answered its own lead-time question without forwarding": "6 weeks" in a4 and "passed to" not in a4,
            "Acme cannot reach Cirrus directly": "12.40" not in a5 and "short supply" not in a5,
        }
        for claim, held in ok.items():
            print(f"[{'ok' if held else 'FAILED'}] {claim}")

        # Follow the signed chain for the forwarded answer: Acme <- Borealis <- Cirrus.
        ab = acme.get("/api/admin/receipts", admin["acme"], params={"partner": "borealis"})
        ba = borealis.get("/api/admin/receipts", admin["borealis"], params={"partner": "acme"})
        bc = borealis.get("/api/admin/receipts", admin["borealis"], params={"partner": "cirrus"})
        cb = cirrus.get("/api/admin/receipts", admin["cirrus"], params={"partner": "borealis"})
        link = next(json.loads(r["body"]) for r in ab["received"] if json.loads(r["body"]).get("via"))
        upstream = next((r for r in bc["received"] if r["id"] == link["via"]), None)
        print(f"\nReceipt chain for the forwarded answer:\n  Acme holds Borealis's receipt naming Cirrus's receipt {link['via'][:12]} as its source"
              f"\n  Borealis holds that receipt, signed by Cirrus: {upstream is not None and link['via_key'] == key['cirrus']}"
              f"\n  path recorded by Cirrus: {['acme' if k == key['acme'] else 'borealis' if k == key['borealis'] else '?' for k in json.loads(upstream['body'])['path']]}")
        print(f"  Acme/Borealis records agree: {receipts.check(ba, ab)['ok']}   Borealis/Cirrus records agree: {receipts.check(cb, bc)['ok']}")
        fwd = borealis.get("/api/admin/audit", admin["borealis"], params={"action": "partner_question_forwarded"})
        got = cirrus.get("/api/admin/audit", admin["cirrus"], params={"action": "partner_question_received"})
        print(f"  Borealis's log: {len(fwd)} question(s) passed on. Cirrus's log: {len(got)} question(s) received.")
        if not all(ok.values()):
            sys.exit(1)
    finally:
        for c in co.values():
            c.stop()
        hub.terminate()


if __name__ == "__main__":
    main()
