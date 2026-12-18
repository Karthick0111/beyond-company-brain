"""Runs connectors: on a schedule, when an admin asks, or from the command line
(`python -m app.sync gdrive|slack|confluence|notion|jira|github|linear|msteams|sharepoint|servicenow|email|all [--retry-failed]`). Every run is recorded in connector_runs.

Files that could not be indexed are remembered and skipped without downloading
until they change at the source; --retry-failed forgets that and tries them all again."""
from __future__ import annotations

import json
import logging
import sys
import threading
import time

from . import db
from .config import settings
from .connectors import email as email_connector
from .connectors import confluence, gdrive, github, jira, linear, msteams, notion, servicenow, sharepoint, slack
from .connectors.base import SyncStats, apply_sync, forget_failures, replace_group_members

log = logging.getLogger("company_brain.sync")
CONNECTORS = {
    gdrive.NAME: {"label": "Google Drive", "module": gdrive},
    slack.NAME: {"label": "Slack", "module": slack},
    confluence.NAME: {"label": "Confluence", "module": confluence},
    notion.NAME: {"label": "Notion", "module": notion},
    jira.NAME: {"label": "Jira", "module": jira},
    github.NAME: {"label": "GitHub", "module": github},
    linear.NAME: {"label": "Linear", "module": linear},
    msteams.NAME: {"label": "Microsoft Teams", "module": msteams},
    sharepoint.NAME: {"label": "SharePoint and OneDrive", "module": sharepoint},
    servicenow.NAME: {"label": "ServiceNow", "module": servicenow},
    email_connector.NAME: {"label": "Email", "module": email_connector},
}
_locks = {name: threading.Lock() for name in CONNECTORS}


def run_gdrive(conn, api, stats: SyncStats) -> None:
    groups: set[str] = set()
    apply_sync(conn, gdrive.NAME, gdrive.collect(api, stats, groups), stats)
    replace_group_members(conn, gdrive.resolve_groups(api, groups, stats))


def run_slack(conn, api, stats: SyncStats) -> None:
    apply_sync(conn, slack.NAME, slack.collect(api, stats), stats)


def run_confluence(conn, api, stats: SyncStats) -> None:
    groups: dict[str, set[str]] = {}
    apply_sync(conn, confluence.NAME, confluence.collect(api, stats, groups), stats)
    replace_group_members(conn, groups)


def run_notion(conn, api, stats: SyncStats) -> None:
    # Notion's API does not expose sharing, so access comes from the admin's CB_NOTION_ACCESS map.
    teams = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM teams")}
    roles = {r["name"].lower(): r["name"] for r in conn.execute("SELECT name FROM roles")}
    apply_sync(conn, notion.NAME, notion.collect(api, stats, teams, roles), stats)


def run_linear(conn, api, stats: SyncStats) -> None:
    groups: dict[str, set[str]] = {}
    apply_sync(conn, linear.NAME, linear.collect(api, stats, groups), stats)
    replace_group_members(conn, groups)


def run_msteams(conn, api, stats: SyncStats) -> None:
    groups: dict[str, set[str]] = {}
    apply_sync(conn, msteams.NAME, msteams.collect(api, stats, groups), stats)
    replace_group_members(conn, groups)


def run_sharepoint(conn, api, stats: SyncStats) -> None:
    groups: dict[str, set[str]] = {}
    apply_sync(conn, sharepoint.NAME, sharepoint.collect(api, stats, groups), stats)
    replace_group_members(conn, groups)


def run_jira(conn, api, stats: SyncStats) -> None:
    # Jira is asked, per active user, which issues that person can browse.
    emails = [r["email"] for r in conn.execute("SELECT email FROM users WHERE active = 1")]
    apply_sync(conn, jira.NAME, jira.collect(api, stats, emails), stats)


def run_servicenow(conn, api, stats: SyncStats) -> None:
    emails = [r["email"] for r in conn.execute("SELECT email FROM users WHERE active = 1")]
    apply_sync(conn, servicenow.NAME, servicenow.collect(api, stats, emails), stats)


def run_email(conn, api, stats: SyncStats) -> None:
    teams = {r["name"].lower(): r["id"] for r in conn.execute("SELECT id, name FROM teams")}
    roles = {r["name"].lower(): r["name"] for r in conn.execute("SELECT name FROM roles")}
    emails = [r["email"] for r in conn.execute("SELECT email FROM users WHERE active = 1")]
    apply_sync(conn, email_connector.NAME, email_connector.collect(api, stats, teams, roles, emails), stats)


_RUNNERS = {email_connector.NAME: run_email, servicenow.NAME: run_servicenow, gdrive.NAME: run_gdrive, slack.NAME: run_slack, confluence.NAME: run_confluence, notion.NAME: run_notion,
            linear.NAME: run_linear, msteams.NAME: run_msteams, sharepoint.NAME: run_sharepoint, jira.NAME: run_jira, github.NAME: lambda conn, api, stats: apply_sync(conn, github.NAME, github.collect(api, stats), stats)}


def run(name: str) -> dict:
    """Run one connector to completion and record the outcome. Never raises."""
    module = CONNECTORS[name]["module"]
    if not module.configured():
        return {"ok": False, "error": "not configured"}
    if not _locks[name].acquire(blocking=False):
        return {"ok": False, "error": "already running"}
    conn = db.connect()
    stats = SyncStats()
    run_id = conn.execute("INSERT INTO connector_runs (connector) VALUES (?)", (name,)).lastrowid
    conn.commit()
    ok, error = True, ""
    try:
        api = module.make_api()
        _RUNNERS[name](conn, api, stats)
    except Exception as exc:  # a connector failure must not take the app down
        ok, error = False, f"{type(exc).__name__}: {exc}"[:500]
        log.exception("Connector %s failed", name)
        conn.rollback()
    finally:
        conn.execute(
            "UPDATE connector_runs SET finished_at = datetime('now'), ok = ?, stats = ?, error = ? WHERE id = ?",
            (int(ok), json.dumps(stats.as_dict()), error, run_id),
        )
        conn.commit()
        conn.close()
        _locks[name].release()
    return {"ok": ok, "error": error, **stats.as_dict()}


def status(conn) -> list[dict]:
    out = []
    for name, info in CONNECTORS.items():
        last = conn.execute(
            "SELECT started_at, finished_at, ok, stats, error FROM connector_runs WHERE connector = ? ORDER BY id DESC LIMIT 1",
            (name,),
        ).fetchone()
        docs = conn.execute("SELECT COUNT(*) AS n FROM documents WHERE connector = ?", (name,)).fetchone()["n"]
        out.append(
            {
                "name": name,
                "label": info["label"],
                "configured": info["module"].configured(),
                "running": _locks[name].locked(),
                "documents": docs,
                "last_run": {**dict(last), "stats": json.loads(last["stats"])} if last else None,
            }
        )
    return out


def start_in_background(name: str) -> None:
    threading.Thread(target=run, args=(name,), daemon=True, name=f"sync-{name}").start()


_stop = threading.Event()
RETRY_MINUTES = (1, 5, 15)


def next_delay(consecutive_failures: int) -> float:
    """Seconds until a source's next sync: the normal interval, or a short back-off after failures."""
    interval = settings.sync_interval_minutes * 60
    if consecutive_failures <= 0:
        return interval
    return min(interval, RETRY_MINUTES[min(consecutive_failures, len(RETRY_MINUTES)) - 1] * 60)


def start_scheduler() -> None:
    if settings.sync_interval_minutes <= 0:
        return
    if not any(info["module"].configured() for info in CONNECTORS.values()):
        return

    def loop() -> None:
        # Each source has its own clock. A failed sync is retried soon (1, 5, then 15 minutes)
        # instead of waiting a whole interval, so one outage does not push content towards
        # the staleness limit; a healthy source is unaffected by another one failing.
        due = {name: 0.0 for name in CONNECTORS}
        failures = {name: 0 for name in CONNECTORS}
        while not _stop.is_set():
            now = time.monotonic()
            for name, info in CONNECTORS.items():
                if not info["module"].configured() or now < due[name]:
                    continue
                result = run(name)
                failures[name] = 0 if result["ok"] or result.get("error") == "already running" else failures[name] + 1
                due[name] = time.monotonic() + next_delay(failures[name])
            _stop.wait(20)

    threading.Thread(target=loop, daemon=True, name="sync-scheduler").start()


def stop_scheduler() -> None:
    _stop.set()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    retry_failed = "--retry-failed" in sys.argv
    target = args[0] if args else "all"
    names = list(CONNECTORS) if target == "all" else [target]
    if any(n not in CONNECTORS for n in names):
        sys.exit(f"Unknown connector. Choose from: {', '.join(CONNECTORS)}, all")
    c = db.connect()
    db.init(c)
    if retry_failed:
        for n in names:
            print(n, "retrying", forget_failures(c, n), "previously failed file(s)")
    c.close()
    failed = False
    for n in names:
        result = run(n)
        print(n, json.dumps(result, indent=2))
        failed = failed or not result["ok"]
    sys.exit(1 if failed else 0)
