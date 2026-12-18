"""Outages and restarts: nothing sent between two companies is lost or sent twice.

    uv run python -m twoco.outage_demo

Acme asks Borealis questions while (1) the network is down and Acme itself is killed and
restarted, and (2) Borealis has crashed. Both answers arrive late, once, in the conversation
they were asked in. Runs against a stand-in for the Totem network."""
import os
import secrets
import subprocess
import sys
import time

import httpx

from app import receipts

from . import ROOT, SHARED_WITH_ACME, Company

PORT = 8804


def main() -> None:
    keys = {n: "tn_test_" + secrets.token_hex(12) for n in ("acme", "borealis")}
    hub = subprocess.Popen([sys.executable, "-m", "twoco.fake_totem", "--port", str(PORT), "--connect", "acme:borealis",
                            *[x for n, k in keys.items() for x in ("--agent", f"{n}:{k}")]], cwd=ROOT)
    net = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", timeout=10)
    password = os.environ.get("CB_DEMO_PASSWORD") or secrets.token_urlsafe(12)
    common = {"CB_TOTEM_BASE_URL": f"http://127.0.0.1:{PORT}", "CB_TOTEM_POLL_SECONDS": "0.3", "CB_FEDERATION_NAME": "", "CB_LLM": "off",
              "CB_FEDERATION_TIMEOUT_S": "4"}
    acme = Company("acme", 8801, "acme", password, {**common, "CB_TOTEM_API_KEY": keys["acme"]})
    borealis = Company("borealis", 8802, "borealis", password, {**common, "CB_TOTEM_API_KEY": keys["borealis"]})
    erin, a_admin, b_admin = "erin@acme.test", "admin@acme.test", "admin@borealis.test"
    checks = {}
    try:
        acme.wait()
        borealis.wait()
        a_key, b_key = acme.get("/api/admin/totem", a_admin)["receipt_key"], borealis.get("/api/admin/totem", b_admin)["receipt_key"]
        acme.post("/api/admin/totem/peers", a_admin, {"name": "borealis", "address": "borealis@fake.totem", "public_key": b_key})
        borealis.post("/api/admin/totem/peers", b_admin, {"name": "acme", "address": "acme@fake.totem", "public_key": a_key})
        for title, classification, body in SHARED_WITH_ACME[:3]:
            borealis.post("/api/documents", b_admin, {"title": title, "body": body, "classification": classification,
                                                      "acl": [{"kind": "team", "ref": "partner:acme"}]})

        def outbox(company, admin):
            o = company.get("/api/admin/totem", admin)["outbox"]
            return f"{o['waiting']} waiting to be sent, {o['answers_awaited']} answer(s) awaited"

        def sent(text):
            return sum(1 for m in net.get("/_control").json()["messages"] if not m["reply"] and text in m["text"])

        def late(conv, seconds=120):
            start = time.time()
            while time.time() - start < seconds:
                msgs = acme.get(f"/api/conversations/{conv}", erin)
                if len(msgs) > 2:
                    return msgs[2:], time.time() - start
                time.sleep(0.5)
            return [], seconds

        def first(text):
            return next((x for x in text.splitlines() if x.strip()), "")

        # ---- 1. The network is down, and then Acme itself is killed.
        q1 = "What is the standard lead time for the A-200 actuator?"
        net.post("/_control", json={"down": True})
        print("1. The network goes down.")
        r = acme.post("/api/chat", erin, {"message": "@borealis " + q1})
        print(f"   Erin (Acme) asks Borealis: {q1}\n   She is told: {first(r['answer'])}")
        print(f"   Acme's outbox: {outbox(acme, a_admin)}. Questions the network has seen: {sent(q1)}")
        acme.halt(hard=True)
        print("   Acme's server is killed (no clean shutdown) and started again.")
        acme.launch()
        acme.wait()
        print(f"   Acme's outbox after the restart: {outbox(acme, a_admin)}")
        net.post("/_control", json={"down": False})
        print("   The network comes back.")
        got, took = late(r["conversation_id"])
        print(f"   {took:.0f} seconds later, in the same conversation:\n      " + "\n      ".join(x for m in got for x in m["content"].splitlines()[:6] if x.strip()))
        checks["the answer to a question asked during the outage arrived, after Acme was killed and restarted"] = len(got) == 1 and "6 weeks" in got[0]["content"]
        checks["that question reached the network exactly once"] = sent(q1) == 1

        # ---- 2. Borealis has crashed. The network is fine and takes the question.
        q2 = "How much torque does the A-200 actuator deliver?"
        borealis.halt(hard=True)
        print("\n2. Borealis's server crashes.")
        r = acme.post("/api/chat", erin, {"message": "@borealis " + q2})
        print(f"   Erin asks: {q2}\n   She is told: {first(r['answer'])}")
        print(f"   Acme's outbox: {outbox(acme, a_admin)}")
        borealis.launch()
        borealis.wait()
        print("   Borealis is started again.")
        got, took = late(r["conversation_id"])
        print(f"   {took:.0f} seconds later, in the same conversation:\n      " + "\n      ".join(x for m in got for x in m["content"].splitlines()[:6] if x.strip()))
        checks["the answer arrived once Borealis was back"] = len(got) == 1 and "18 Nm" in got[0]["content"]
        time.sleep(2)
        replies = [m for m in net.get("/_control").json()["messages"] if m["reply"] and "18 Nm" in m["text"]]
        checks["Borealis answered that question exactly once"] = sent(q2) == 1 and len(replies) == 1
        checks["nothing is left waiting on either side"] = outbox(acme, a_admin).startswith("0 waiting to be sent, 0") and outbox(borealis, b_admin).startswith("0 waiting")

        ours = acme.get("/api/admin/receipts", a_admin, params={"partner": "borealis"})
        theirs = borealis.get("/api/admin/receipts", b_admin, params={"partner": "acme"})
        result = receipts.check(theirs, ours)
        checks[f"signed receipts on both sides agree ({result['counts']['issued']} issued by Borealis, {result['counts']['acknowledged']} acknowledged by Acme)"] = \
            result["ok"] and result["counts"]["issued"] == 2 == result["counts"]["acknowledged"]
        print()
        for claim, held in checks.items():
            print(f"[{'ok' if held else 'FAILED'}] {claim}")
        if not all(checks.values()):
            sys.exit(1)
    finally:
        acme.stop()
        borealis.stop()
        hub.terminate()


if __name__ == "__main__":
    main()
