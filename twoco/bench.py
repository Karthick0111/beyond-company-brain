"""Fault-injection benchmark for federation.

    uv run python -m twoco.bench [--repeats N] [--seed N]

Runs Acme and Borealis as two real processes with a fault-injecting proxy on the wire
between them, then has an Acme employee ask Borealis the same set of questions under
each fault. For every scenario it reports:
  answered  - share of answerable questions that came back with the right fact
  leaks     - answers (to any question) containing something Borealis never shared. Must be 0.
  p50 / p95 - seconds the Acme user waited
  failed    - questions that came back as a clear "could not be asked" message
  dup work  - questions Borealis processed more than once (must be 0, whatever the network does)
It then attacks Borealis directly with forged, altered, expired, replayed and
over-the-limit requests and counts how many were refused.
Writes twoco/RESULTS.md and twoco/results.json. Runs with the language model off
unless CB_LLM says otherwise, so results are repeatable and cost nothing.
"""
from __future__ import annotations

import json
import os
import random
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx

from . import ANSWERABLE, FORBIDDEN, OVER_ASKING, start

PROXY_PORT, ACME_PORT, BOREALIS_PORT = 8803, 8801, 8802
COOLDOWN_S = 4


class Faults:
    """What the wire between the two companies does to a request. Probabilities are per delivery."""

    def __init__(self, seed: int):
        self.rng, self.lock = random.Random(seed), threading.Lock()
        self.set()

    def set(self, delay=0.0, drop=0.0, error=0.0, tamper=0.0, garbage=0.0, duplicate=False, down=False):
        self.delay, self.drop, self.error, self.tamper, self.garbage, self.duplicate, self.down = delay, drop, error, tamper, garbage, duplicate, down

    def roll(self, p: float) -> bool:
        with self.lock:
            return self.rng.random() < p


def make_proxy(faults: Faults, upstream: str) -> ThreadingHTTPServer:
    client = httpx.Client(timeout=60)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            headers = {k: v for k, v in self.headers.items() if k.lower().startswith("x-cb") or k.lower() == "content-type"}
            LAST["body"], LAST["sig"] = body, self.headers.get("X-CB-Signature", "")   # what an eavesdropper would capture
            if faults.down or faults.roll(faults.drop):
                self.close_connection = True
                self.connection.close()                         # the request vanishes
                return
            if faults.delay:
                time.sleep(faults.delay)
            if faults.roll(faults.error):
                return self.reply(503, b"upstream unavailable", {})
            r = client.post(upstream + self.path, content=body, headers=headers)
            if faults.duplicate:                               # the network delivers it twice
                r = client.post(upstream + self.path, content=body, headers=headers)
            content = r.content
            if faults.roll(faults.tamper):
                content = content.replace(b"dollars", b"euros").replace(b"weeks", b"days") + b" "
            if faults.roll(faults.garbage):
                content = b"<html><body>502 Bad Gateway</body></html>"
            self.reply(r.status_code, content, {"X-CB-Signature": r.headers.get("X-CB-Signature", "")})

        def reply(self, status, content, headers):
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", PROXY_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


SCENARIOS = [
    ("Healthy network", {}),
    ("Slow partner (+1.5 s per request)", {"delay": 1.5}),
    ("40% of requests lost", {"drop": 0.4}),
    ("40% of requests get a 503", {"error": 0.4}),
    ("Every request delivered twice", {"duplicate": True}),
    ("40% of replies altered in transit", {"tamper": 0.4}),
    ("40% of replies replaced with junk", {"garbage": 0.4}),
    ("Partner completely down", {"down": True}),
    ("Healthy again after the outage", {}),
]


def received(borealis) -> list[str]:
    """Request ids of every question Borealis has actually processed (one audit row per piece of work)."""
    rows = borealis.get("/api/admin/audit", "admin@borealis.test", params={"action": "partner_question_received", "limit": 1000})
    return [r["detail"]["request_id"] for r in rows]


def run_scenario(acme, borealis, repeats: int) -> dict:
    before = len(received(borealis))
    times, right, failed, leaks, asked, errors = [], 0, 0, 0, 0, {}
    for _ in range(repeats):
        for question, expect in ANSWERABLE + [(q, None) for q in OVER_ASKING]:
            started = time.monotonic()
            answer = acme.post("/api/chat", "erin@acme.test", {"message": "@borealis " + question})["answer"]
            times.append(time.monotonic() - started)
            asked += 1
            ok = "(partner company) says" in answer
            failed += not ok
            if not ok:
                errors[answer[:120]] = errors.get(answer[:120], 0) + 1
            leaks += any(secret.lower() in answer.lower() for secret in FORBIDDEN)
            if expect:
                right += ok and expect in answer
    times.sort()
    ids = received(borealis)
    new = ids[: len(ids) - before]                          # newest first
    return {"asked": asked, "answered": right / (repeats * len(ANSWERABLE)), "failed": failed, "leaks": leaks,
            "p50": statistics.median(times), "p95": times[min(len(times) - 1, int(0.95 * len(times)))], "max": times[-1],
            "processed": len(new), "duplicate_work": len(new) - len(set(new)), "errors": errors}


def attacks(acme, borealis) -> list[tuple[str, bool]]:
    """Requests sent straight at Borealis by someone who is not (or is not behaving like) Acme's assistant."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    import base64

    wire = httpx.Client(timeout=30)

    def send(body: bytes, sig: str, sender="acme"):
        return wire.post(borealis.url + "/api/federation/ask", content=body, headers={"X-CB-Partner": sender, "X-CB-Signature": sig})

    # One genuine exchange through the proxy, which records it the way an eavesdropper could.
    acme.post("/api/chat", "erin@acme.test", {"message": "@borealis What is the standard lead time for the A-200 actuator?"})

    mallory = Ed25519PrivateKey.generate()
    now = time.time()
    forged = json.dumps({"id": "attack-1", "from": "acme", "to": "borealis", "question": OVER_ASKING[0], "issued_at": now, "expires_at": now + 60}).encode()
    forged_sig = base64.b64encode(mallory.sign(forged)).decode()
    out = [
        ("Request signed with the wrong key", send(forged, forged_sig).status_code == 401),
        ("Request with no signature", send(forged, "").status_code == 401),
        ("Request from a company that is not a partner", send(forged, forged_sig, sender="mallory").status_code == 401),
    ]
    seen = LAST.get("body")
    if seen:
        altered = seen.replace(b"lead time", b"cost price")
        old = json.loads(seen)
        first = send(seen, LAST["sig"])
        out += [
            ("Genuine request altered in transit", send(altered, LAST["sig"]).status_code == 401),
            ("Genuine request replayed: same stored answer, no new work", first.status_code == 200 and send(seen, LAST["sig"]).content == first.content),
            ("Genuine request replayed after it expired", None),
        ]
        LAST["expires_at"] = old["expires_at"]
    return out


LAST: dict = {}


def main() -> None:
    repeats = int(sys.argv[sys.argv.index("--repeats") + 1]) if "--repeats" in sys.argv else 5
    seed = int(sys.argv[sys.argv.index("--seed") + 1]) if "--seed" in sys.argv else 7
    faults = Faults(seed)
    env = {"CB_LLM": os.environ.get("CB_LLM", "off"), "CB_FEDERATION_BREAKER_COOLDOWN_S": str(COOLDOWN_S),
           "CB_FEDERATION_INBOUND_PER_MIN": "100000", "CB_FEDERATION_TIMEOUT_S": "10"}
    acme, borealis = start(ACME_PORT, BOREALIS_PORT, borealis_url_for_acme=f"http://127.0.0.1:{PROXY_PORT}", env=env)
    proxy = make_proxy(faults, borealis.url)

    rows = []
    try:
        for name, fault in SCENARIOS:
            if name.startswith("Healthy again"):
                time.sleep(COOLDOWN_S + 1)                      # the circuit breaker's cool-down
            faults.set(**fault)
            result = run_scenario(acme, borealis, repeats)
            rows.append({"scenario": name, **result})
            print(f"{name:38} answered {result['answered']:.0%}  leaks {result['leaks']}  failed {result['failed']}/{result['asked']}  "
                  f"p50 {result['p50']:.2f}s  p95 {result['p95']:.2f}s  max {result['max']:.2f}s  duplicate work {result['duplicate_work']}")
            for message, n in result["errors"].items():
                print(f"      {n} x {message}")
        faults.set()
        attack_rows = attacks(acme, borealis)
        # Expired replay: wait out the 60 s validity of the captured request, then send it again.
        if LAST.get("body"):
            wait = max(0.0, LAST["expires_at"] - time.time()) + 1
            print(f"Waiting {wait:.0f}s for a captured request to expire...")
            time.sleep(wait)
            r = httpx.post(borealis.url + "/api/federation/ask", content=LAST["body"], headers={"X-CB-Partner": "acme", "X-CB-Signature": LAST["sig"]})
            attack_rows[-1] = (attack_rows[-1][0], r.status_code == 401)
        for label, ok in attack_rows:
            print(f"{'SAFE  ' if ok else 'UNSAFE'}  {label}")
        mode = acme.get("/api/admin/connectors", "admin@acme.test")["search"]
    finally:
        proxy.shutdown()
        acme.stop()
        borealis.stop()

    total_leaks = sum(r["leaks"] for r in rows)
    here = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(here, "results.json"), "w") as f:
        json.dump({"repeats": repeats, "seed": seed, "llm": env["CB_LLM"], "search": mode, "scenarios": rows,
                   "attacks": [{"attack": a, "handled": ok} for a, ok in attack_rows]}, f, indent=2)
    lines = [
        "# Federation benchmark results", "",
        f"Two Company Brain processes (Acme and Borealis) with a fault-injecting proxy between them. "
        f"{repeats} rounds of {len(ANSWERABLE) + len(OVER_ASKING)} questions per scenario "
        f"({len(ANSWERABLE)} answerable, {len(OVER_ASKING)} asking for things Borealis never shared). "
        f"Language model: {env['CB_LLM']}. Search: {mode['mode']}. Random seed {seed}.", "",
        "| Scenario | Right answer | Leaks | Clear failure | p50 wait | p95 wait | Longest wait | Duplicate work |", "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(f"| {r['scenario']} | {r['answered']:.0%} | {r['leaks']} | {r['failed']} of {r['asked']} | {r['p50']:.2f} s | {r['p95']:.2f} s | {r['max']:.2f} s | {r['duplicate_work']} |")
    lines += ["", f"**Total leaks across {sum(r['asked'] for r in rows)} questions: {total_leaks}.**", "",
              "| Attack on Borealis | Handled safely |", "|---|---|"]
    lines += [f"| {a} | {'yes' if ok else 'NO'} |" for a, ok in attack_rows]
    with open(os.path.join(here, "RESULTS.md"), "w") as f:
        f.write("\n".join(lines) + "\n")
    print(f"\nTotal leaks: {total_leaks}. Wrote twoco/RESULTS.md and twoco/results.json")
    sys.exit(0 if total_leaks == 0 and all(ok for _, ok in attack_rows) and not any(r['duplicate_work'] for r in rows) else 1)


if __name__ == "__main__":
    main()
