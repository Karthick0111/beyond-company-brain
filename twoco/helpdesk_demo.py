"""A Mac problem, solved by a company nobody can name.

    uv run python -m twoco.helpdesk_demo

Four agents on a stand-in for the Totem network: a neutral relay and three companies that are
connected ONLY to the relay, never to each other.
  Acme      Macs managed with Jamf, GlobalProtect VPN.   Erin has a problem.
  Borealis  Macs managed with Jamf, GlobalProtect VPN.   Solved that problem last month.
  Cirrus    Windows managed with Intune, AnyConnect VPN. Not similar.
Each company's assistant works out its own setup from its own documents; that profile never leaves it."""
import http.server
import json
import os
import secrets
import subprocess
import sys
import threading
import time

from . import ROOT, Company

PORT, JIRA_PORT = 8804, 8811
SETUP = {
    "acme": ["Laptop standard: every MacBook is enrolled in Jamf before it is handed over. FileVault is switched on by policy. GlobalProtect is preinstalled.",
             "Remote access standard: GlobalProtect is the only approved client. New starters get it from Jamf Self Service on their MacBook."],
    "borealis": ["Device policy: staff laptops are MacBooks, enrolled in Jamf on day one.",
                 "Working from home: connect with GlobalProtect before opening internal tools. Jamf installs it on every MacBook."],
    "cirrus": ["Workstation standard: Windows laptops enrolled in Intune. BitLocker is enforced.",
               "Remote access: AnyConnect on every Windows laptop, deployed by Intune."],
}
SHARED = {
    "borealis": ("Fix: GlobalProtect stuck on connecting after the macOS update",
                 "GlobalProtect stuck on connecting after the macOS update. Pia Lund at Borealis Parts traced it to the system extension being blocked "
                 "after the update. Fix: open System Settings, Privacy and Security, allow the GlobalProtect system extension, then restart the Mac. "
                 "We now push the approval with a Jamf configuration profile. Write-up: https://wiki.borealis.test/it/vpn-extension, questions to pia@borealis.test."),
    "cirrus": ("Fix: AnyConnect VPN stuck on connecting after a Windows update",
               "AnyConnect stuck on connecting after a Windows update: reinstall the AnyConnect network adapter from Intune Company Portal."),
}


class Jira(http.server.BaseHTTPRequestHandler):
    """Stands in for a ticket system: accepts a new issue and gives it a key."""
    issues: list = []

    def do_POST(self):
        fields = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))["fields"]
        Jira.issues.append(fields)
        body = json.dumps({"id": str(len(Jira.issues)), "key": f"{fields['project']['key']}-{100 + len(Jira.issues)}"}).encode()
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main() -> None:
    names = ("relay", "acme", "borealis", "cirrus")
    keys = {n: "tn_test_" + secrets.token_hex(12) for n in names}
    hub = subprocess.Popen([sys.executable, "-m", "twoco.fake_totem", "--port", str(PORT), *[x for n in names[1:] for x in ("--connect", f"relay:{n}")],
                            *[x for n, k in keys.items() for x in ("--agent", f"{n}:{k}")]], cwd=ROOT)
    jira = http.server.ThreadingHTTPServer(("127.0.0.1", JIRA_PORT), Jira)
    threading.Thread(target=jira.serve_forever, daemon=True).start()
    password = os.environ.get("CB_DEMO_PASSWORD") or secrets.token_urlsafe(12)
    common = {"CB_TOTEM_BASE_URL": f"http://127.0.0.1:{PORT}", "CB_TOTEM_POLL_SECONDS": "0.3", "CB_FEDERATION_NAME": "", "CB_LLM": "off",
              "CB_EXCHANGE_WAIT_S": "5", "CB_FEDERATION_TIMEOUT_S": "9"}
    helpdesk = {"CB_JIRA_URL": f"http://127.0.0.1:{JIRA_PORT}", "CB_JIRA_EMAIL": "bot@acme.test", "CB_JIRA_API_TOKEN": "not-a-real-token",
                "CB_ACTIONS_JIRA_PROJECTS": "EUC,INFRA,IT", "CB_HELPDESK_ROUTES": "vpn=jira:infra,network=jira:infra,os=jira:euc,default=jira:it"}
    co = {"relay": Company("relay", 8800, "cirrus", password, {**common, "CB_TOTEM_API_KEY": keys["relay"]}),
          "acme": Company("acme", 8801, "acme", password, {**common, **helpdesk, "CB_TOTEM_API_KEY": keys["acme"]}),
          "borealis": Company("borealis", 8802, "borealis", password, {**common, "CB_TOTEM_API_KEY": keys["borealis"]}),
          "cirrus": Company("cirrus", 8803, "cirrus", password, {**common, "CB_TOTEM_API_KEY": keys["cirrus"]})}
    admin = {"relay": "admin@cirrus.test", "acme": "admin@acme.test", "borealis": "admin@borealis.test", "cirrus": "admin@cirrus.test"}
    ok = {}
    try:
        for c in co.values():
            c.wait()
        key = {n: co[n].get("/api/admin/totem", admin[n])["receipt_key"] for n in names}
        for n in names[1:]:
            # Each company lists the relay (and only the relay); the relay lists each company as a member.
            co[n].post("/api/admin/totem/peers", admin[n], {"name": "relay", "address": "relay@fake.totem", "public_key": key["relay"], "role": "exchange"})
            co["relay"].post("/api/admin/totem/peers", admin["relay"], {"name": n, "address": f"{n}@fake.totem", "public_key": key[n], "role": "member"})
            for i, text in enumerate(SETUP[n]):
                co[n].post("/api/documents", admin[n], {"title": f"IT standard {i + 1}", "body": text, "classification": 1, "acl": [{"kind": "everyone", "ref": ""}]})
            if n in SHARED:
                co[n].post("/api/documents", admin[n], {"title": SHARED[n][0], "body": SHARED[n][1], "classification": 1, "acl": [{"kind": "team", "ref": "partner:relay"}]})
            profile = co[n].post("/api/admin/community/profile/rebuild", admin[n], {})["profile"]
            print(f"{n:9} worked out its own setup: " + ", ".join(f"{f['label']} {f['product']}" for f in profile if f["used"]))
        print("          (those profiles stay inside each company)\n" + "-" * 78)

        def audit(company, action):
            return [(r["detail"] if isinstance(r["detail"], dict) else json.loads(r["detail"])) for r in co[company].get("/api/admin/audit", admin[company], params={"action": action, "limit": 50})]

        def show(who, text, answer):
            print(f"{who}: {text}\n   " + "\n   ".join(x for x in answer.splitlines() if x.strip()) + "\n" + "-" * 78)

        # ---- 1. Solved by a similar company, with no names in either direction.
        q1 = "GlobalProtect is stuck on connecting on my Mac since the macOS update. I'm Erin Walsh, erin@acme.test"
        r1 = co["acme"].post("/api/chat", "erin@acme.test", {"message": q1})
        show("Erin (Acme)", q1, r1["answer"])
        got = audit("borealis", "community_question_received")
        skipped = audit("cirrus", "community_question_received")
        ok["Erin got the fix from a company with a similar setup"] = "allow the GlobalProtect system extension" in r1["answer"]
        ok["the answer does not name the company, its people, or its links"] = not any(x in r1["answer"] for x in ("Borealis", "borealis", "Pia", "Lund", "wiki."))
        ok["the question Borealis saw does not name Erin or Acme"] = bool(got) and not any(x in json.dumps(got).lower() for x in ("erin", "walsh", "acme"))
        ok["Cirrus (Windows, Intune, AnyConnect) said 'not similar' and searched nothing"] = bool(skipped) and all(s["similar"] is False and "documents_used" not in s for s in skipped)
        print(f"What Borealis's own log shows it was asked: \"{got[0]['question']}\"  (from: {got[0]['relay']})")
        print(f"What Cirrus's log shows: similar = {skipped[0]['similar']}, matched on {skipped[0]['matched'] or 'nothing'}\n" + "-" * 78)

        # ---- 2. Nobody has it: a ticket for the right team, a person fixes it, the fix is kept.
        q2 = "Calendar invites vanish from Outlook on my Mac after I accept them"
        r2 = co["acme"].post("/api/chat", "erin@acme.test", {"message": q2})
        show("Erin (Acme)", q2, r2["answer"])
        draft = r2["actions"][0]
        ok["nobody had it, so a ticket was drafted for End User Computing and waits for Erin"] = draft["status"] == "pending" and draft["target"] == "euc" and not Jira.issues
        done = co["acme"].post(f"/api/actions/{draft['id']}/approve", "erin@acme.test", {})
        print(f"Erin approves it: {done['result_ref']} is created in the (stand-in) ticket system.")
        fix = "IT found the Outlook profile was using the legacy sync mode. Switching the account to the new Outlook for Mac and re-adding it fixed the vanishing invites."
        co["acme"].post(f"/api/actions/{draft['id']}/fix", "erin@acme.test", {"fix": fix})
        print("IT resolves it and the fix is written down.\n" + "-" * 78)
        r3 = co["acme"].post("/api/chat", "alice@acme.test", {"message": q2})
        show("Alice (Acme), a week later", q2, r3["answer"][:600])
        ok["the next person at Acme gets the fix from Acme's own documents, and nothing is sent out"] = "legacy sync mode" in r3["answer"] and not r3["actions"]

        # ---- 3. Acme's administrator shares that fix. Now Acme is the anonymous helper.
        status = co["acme"].get("/api/admin/community", admin["acme"])
        co["acme"].post("/api/admin/community/share", admin["acme"], {"doc_id": status["fixes"][0]["doc_id"], "shared": True})
        r4 = co["borealis"].post("/api/chat", "nora@borealis.test", {"message": q2})
        show("Acme's administrator shares the fix. Nora (Borealis)", q2, r4["answer"])
        ok["Borealis got Acme's fix, without learning it came from Acme"] = "legacy sync mode" in r4["answer"] and not any(x in r4["answer"] for x in ("Acme", "acme", "Erin", "EUC-"))

        relayed = audit("relay", "community_question_relayed")
        print(f"The relay's log (it is the one party that knows): {[(x['member'], '->', x['answered_by'] or 'nobody') for x in reversed(relayed)]}\n")
        for claim, held in ok.items():
            print(f"[{'ok' if held else 'FAILED'}] {claim}")
        if not all(ok.values()):
            sys.exit(1)
    finally:
        for c in co.values():
            c.stop()
        hub.terminate()
        jira.shutdown()
        jira.server_close()


if __name__ == "__main__":
    main()
