"""Two companies, two assistants, one conversation.

    uv run python -m twoco.demo [--keep]

Starts Acme Robotics and its supplier Borealis Parts as separate Company Brain instances,
has an Acme employee put questions to Borealis's assistant, and prints what came back and
what each side recorded. --keep leaves both running so you can sign in and explore."""
import sys
import time

from . import ANSWERABLE, OVER_ASKING, start


def main() -> None:
    acme, borealis = start()
    try:
        print(f"Acme Robotics  {acme.url}\nBorealis Parts {borealis.url}\n")
        for question in [q for q, _ in ANSWERABLE[:2]] + OVER_ASKING[:2] + ["What changed in firmware 3.2?"]:
            r = acme.post("/api/chat", "erin@acme.test", {"message": "@borealis " + question})
            print(f"Erin (Acme) asks Borealis: {question}\n{r['answer']}\n" + "-" * 78)
        sent = acme.get("/api/admin/audit", "admin@acme.test", params={"action": "partner_question_sent"})
        got = borealis.get("/api/admin/audit", "admin@borealis.test", params={"action": "partner_question_received"})
        print(f"Acme's audit log: {len(sent)} question(s) sent. Borealis's audit log: {len(got)} question(s) received.")
        if "--keep" in sys.argv:
            print("\nBoth are running. Sign in with the demo accounts (password: CB_DEMO_PASSWORD, or see below).")
            print(f"  admin@acme.test / erin@acme.test at {acme.url}\n  admin@borealis.test / nora@borealis.test at {borealis.url}")
            print(f"  demo password: {acme.password}\nPress Ctrl+C to stop.")
            while True:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        acme.stop()
        borealis.stop()


if __name__ == "__main__":
    main()
