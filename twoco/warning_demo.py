"""A problem that hits three companies never becomes a ticket at the fourth.

    uv run python -m twoco.warning_demo

Six agents on a stand-in for the Totem network: a neutral relay and five companies that all run
Macs managed with Jamf and the GlobalProtect VPN, connected ONLY to the relay.
  Borealis  solved the problem last month and shared the fix.
  Acme, Cirrus, Dune  hit it one after another, each wording it differently.
  Ember     has not hit it yet.
Shown: the fix gathers a track record as companies report whether it worked; the relay sees the
same problem at three members and warns the rest; Ember's administrator publishes the warning; an
Ember employee who then hits the problem is answered at home, and no question leaves Ember."""
import json
import os
import secrets
import subprocess
import sys
import time

from . import ROOT, Company

PORT = 8814
MEMBERS = {"acme": ("acme", "erin@acme.test", "admin@acme.test"), "borealis": ("borealis", "nora@borealis.test", "admin@borealis.test"),
           "cirrus": ("cirrus", "tariq@cirrus.test", "admin@cirrus.test"), "dune": ("acme", "alice@acme.test", "admin@acme.test"),
           "ember": ("borealis", "nora@borealis.test", "admin@borealis.test")}
SETUP = ["Laptop standard: every MacBook is enrolled in Jamf before it is handed over. GlobalProtect is preinstalled.",
         "Remote access standard: GlobalProtect is the only approved client. New starters get it from Jamf Self Service on their MacBook."]
FIX = ("Fix: GlobalProtect stuck on connecting after the macOS update",
       "GlobalProtect stuck on connecting after the macOS update. Pia Lund at Borealis Parts traced it to the system extension being blocked after "
       "the update. Fix: open System Settings, Privacy and Security, allow the GlobalProtect system extension, then restart the Mac. "
       "Write-up: https://wiki.borealis.test/it/vpn-extension")
ASKED = {"acme": "GlobalProtect is stuck on connecting on my Mac since the macOS update",
         "cirrus": "After last night's macOS upgrade GlobalProtect hangs at 'connecting' on my MacBook",
         "dune": "My Mac can't reach the VPN since I installed the new macOS; GlobalProtect never finishes connecting",
         "ember": "GlobalProtect just sits on connecting on my MacBook after today's macOS update"}


def main() -> None:
    names = ("relay", *MEMBERS)
    keys = {n: "tn_test_" + secrets.token_hex(12) for n in names}
    hub = subprocess.Popen([sys.executable, "-m", "twoco.fake_totem", "--port", str(PORT), *[x for n in MEMBERS for x in ("--connect", f"relay:{n}")],
                            *[x for n, k in keys.items() for x in ("--agent", f"{n}:{k}")]], cwd=ROOT)
    password = os.environ.get("CB_DEMO_PASSWORD") or secrets.token_urlsafe(12)
    common = {"CB_TOTEM_BASE_URL": f"http://127.0.0.1:{PORT}", "CB_TOTEM_POLL_SECONDS": "0.3", "CB_FEDERATION_NAME": "", "CB_LLM": "off",
              "CB_EXCHANGE_WAIT_S": "6", "CB_FEDERATION_TIMEOUT_S": "10", "CB_EXCHANGE_ALERT_MEMBERS": "3"}
    co = {"relay": Company("relay", 8820, "cirrus", password, {**common, "CB_TOTEM_API_KEY": keys["relay"]})}
    for i, (n, (dataset, _, _)) in enumerate(MEMBERS.items()):
        co[n] = Company(n, 8821 + i, dataset, password, {**common, "CB_TOTEM_API_KEY": keys[n]})
    admin = {"relay": "admin@cirrus.test", **{n: m[2] for n, m in MEMBERS.items()}}
    person = {n: m[1] for n, m in MEMBERS.items()}
    ok = {}
    try:
        for c in co.values():
            c.wait()
        key = {n: co[n].get("/api/admin/totem", admin[n])["receipt_key"] for n in names}
        for n in MEMBERS:
            co[n].post("/api/admin/totem/peers", admin[n], {"name": "relay", "address": "relay@fake.totem", "public_key": key["relay"], "role": "exchange"})
            co["relay"].post("/api/admin/totem/peers", admin["relay"], {"name": n, "address": f"{n}@fake.totem", "public_key": key[n], "role": "member"})
            for i, text in enumerate(SETUP):
                co[n].post("/api/documents", admin[n], {"title": f"IT standard {i + 1}", "body": text, "classification": 1, "acl": [{"kind": "everyone", "ref": ""}]})
            co[n].post("/api/admin/community/profile/rebuild", admin[n], {})
        co["borealis"].post("/api/documents", admin["borealis"], {"title": FIX[0], "body": FIX[1], "classification": 1, "acl": [{"kind": "team", "ref": "partner:relay"}]})
        print("Five companies, all Macs with Jamf and GlobalProtect, each connected only to the relay. Borealis has shared one fix.\n" + "-" * 78)

        def audit(company, action):
            return [(r["detail"] if isinstance(r["detail"], dict) else json.loads(r["detail"])) for r in co[company].get("/api/admin/audit", admin[company], params={"action": action, "limit": 50})]

        def until(check, seconds=20):
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                got = check()
                if got:
                    return got
                time.sleep(0.4)
            return check()

        def line(answer, starts):
            return next((x.strip() for x in answer.splitlines() if x.strip().startswith(starts)), "(not said)")

        # ---- 1. Three companies hit it. Each gets the fix, sees how it has done so far, and says whether it worked.
        records = []
        for i, n in enumerate(("acme", "cirrus", "dune")):
            r = co[n].post("/api/chat", person[n], {"message": ASKED[n]})
            got = "allow the GlobalProtect system extension" in r["answer"]
            record = line(r["answer"], ("Track record", "Nobody has reported"))
            records.append(record)
            print(f"{n.title()} employee: \"{ASKED[n]}\"\n   got the fix from an unnamed company: {'yes' if got else 'NO'}\n   {record}")
            answer_id = next((s.get("community_answer") for s in r["sources"] if s.get("community_answer")), None)
            if got and answer_id:
                co[n].post(f"/api/community/answers/{answer_id}/outcome", person[n], {"worked": True})
                until(lambda want=i + 1: len(audit("relay", "community_outcome_recorded")) >= want)
                print("   they try it and report: it worked")
            ok[f"{n.title()} got the fix without anyone being named"] = got and not any(x in r["answer"] for x in ("Borealis", "Pia", "wiki."))
        ok["the fix's track record grew as companies reported"] = ("Nobody has reported" in records[0] and "worked for 1" in records[1] and "worked for 2" in records[2])
        print("-" * 78)

        # ---- 2. The relay has now seen the same problem at three members. It warns the one that has not asked.
        pattern = until(lambda: [p for p in co["relay"].get("/api/admin/community", admin["relay"])["patterns"] if p["companies"] >= 3 and p["warned"]])
        ok["the relay recognised three differently worded questions as one problem"] = bool(pattern)
        if pattern:
            print(f"The relay's view: \"{pattern[0]['problem']}\"\n   members with this problem: {pattern[0]['companies']}; fix worked for {pattern[0]['worked']}, not for {pattern[0]['failed']}; others warned: yes")
        warning = until(lambda: co["ember"].get("/api/admin/community", admin["ember"])["advisories"])
        ok["Ember, which never asked, received the warning"] = bool(warning)
        elsewhere = {n: len(co[n].get("/api/admin/community", admin[n])["advisories"]) for n in ("acme", "cirrus", "dune", "borealis")}
        ok["the companies that already had the fix were not sent it again"] = not any(elsewhere.values())
        w = warning[0] if warning else {"id": 0, "companies": 0, "state": "", "fix": "", "worked": 0, "failed": 0, "problem": ""}
        print(f"Ember's administrator sees: {w['companies']} companies with a similar setup report \"{w['problem'][:70]}...\"\n"
              f"   fix known: {'yes' if w['fix'] else 'no'} (worked for {w['worked']}, not for {w['failed']}); status: {w['state']}")
        ok["the warning names no company or person"] = bool(w["fix"]) and not any(x in json.dumps(w) for x in ("Borealis", "Acme", "Cirrus", "Dune", "Pia", "Erin", "wiki."))
        before = co["ember"].post("/api/chat", "omar@borealis.test", {"message": "anything about GlobalProtect system extension?"})
        ok["Ember's employees see nothing of it until the administrator publishes it"] = "allow the GlobalProtect system extension" not in before["answer"]
        co["ember"].post(f"/api/admin/community/advisories/{w['id']}", admin["ember"], {"action": "publish"})
        print("   the administrator reads it and publishes it to everyone at Ember\n" + "-" * 78)

        # ---- 3. An Ember employee hits the problem. The answer is already at home.
        asked_before = len(audit("relay", "community_question_relayed"))
        r = co["ember"].post("/api/chat", person["ember"], {"message": ASKED["ember"]})
        print(f"Ember employee: \"{ASKED['ember']}\"\n   " + "\n   ".join(x for x in r["answer"].splitlines() if x.strip())[:900])
        time.sleep(1.5)
        ok["the Ember employee got the fix from Ember's own documents"] = "allow the GlobalProtect system extension" in r["answer"] and "Not from our own IT" in r["answer"]
        ok["no question left Ember, and no ticket was needed"] = len(audit("relay", "community_question_relayed")) == asked_before and not r["actions"]
        print("-" * 78)
        for claim, held in ok.items():
            print(f"[{'ok' if held else 'FAILED'}] {claim}")
        if not all(ok.values()):
            sys.exit(1)
    finally:
        for c in co.values():
            c.stop()
        hub.terminate()


if __name__ == "__main__":
    main()
