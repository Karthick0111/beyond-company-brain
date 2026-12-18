"""Deleting what is no longer needed, at start-up and then every hour.

  * conversations older than CB_RETENTION_DAYS (off by default)
  * memories the assistant has not saved or recalled for CB_MEMORY_KEEP_DAYS
  * on a relay: a problem's text after the alert window, and who asked, answered and reported after CB_EXCHANGE_KEEP_DAYS
The audit log is not touched here.
"""
from __future__ import annotations

import logging
import sqlite3
import threading

from . import audit, community, db, memory
from .config import settings

log = logging.getLogger("company_brain.housekeeping")
EVERY_SECONDS = 3600
_stop = threading.Event()
_worker: threading.Thread | None = None


def run(conn: sqlite3.Connection) -> dict:
    done = {"conversations": 0, "memories": 0}
    if settings.retention_days > 0:
        done["conversations"] = conn.execute("DELETE FROM conversations WHERE created_at < datetime('now', ?)", (f"-{settings.retention_days} days",)).rowcount
        conn.commit()
    done["memories"] = memory.expire(conn, settings.memory_keep_days)
    if done["memories"]:
        audit.log(conn, None, "memories_expired", count=done["memories"], unused_days=settings.memory_keep_days)
    done.update(community.cleanup(conn))
    return done


def start() -> None:
    global _worker
    if _worker is not None:
        return
    _stop.clear()

    def loop() -> None:
        while not _stop.wait(EVERY_SECONDS):
            conn = db.connect()
            try:
                run(conn)
            except Exception:
                log.exception("Housekeeping failed; it will be tried again in an hour")
            finally:
                conn.close()

    _worker = threading.Thread(target=loop, daemon=True, name="housekeeping")
    _worker.start()


def stop() -> None:
    global _worker
    _stop.set()
    _worker = None
