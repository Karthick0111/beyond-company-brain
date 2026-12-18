"""Alert emails to administrators.

Used for the few things that need a person and that nobody may be looking at the Admin
screen to see. Off until CB_SMTP_HOST and CB_SMTP_FROM are set.

  * Stored first, then sent, and retried (after 1, 5, 15, then every 60 minutes, for a day).
    The first alert is about the network being unreachable, so the mail server often is too:
    the email then arrives when the connection is back, saying when it happened.
  * Goes to every active administrator, or to CB_ALERT_EMAILS if that is set. One message,
    recipients in Bcc, so administrators' addresses are not shown to each other's mail systems.
  * Plain text, no document content, nothing a person asked. Host names and times only.
  * The connection is encrypted (STARTTLS by default, certificate checked). With
    CB_SMTP_SECURITY=none the username and password are never sent.
"""
from __future__ import annotations

import json
import logging
import smtplib
import sqlite3
import ssl
import threading
import time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid

from . import audit, db
from .config import settings

log = logging.getLogger("company_brain.mailer")
RETRY_MINUTES = (1, 5, 15, 60)
KEEP_TRYING_HOURS = 24
_wake = threading.Event()
_stop = threading.Event()
_worker: threading.Thread | None = None


def enabled() -> bool:
    return bool(settings.smtp_host and settings.smtp_from)


def recipients(conn: sqlite3.Connection) -> list[str]:
    if settings.alert_emails:
        return list(settings.alert_emails)
    return [r["email"] for r in conn.execute("SELECT email FROM users WHERE is_admin = 1 AND active = 1 ORDER BY email")]


def deliver(to: list[str], subject: str, body: str) -> None:
    """Hand one message to the mail server. Raises on any failure. Tests replace this."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = settings.smtp_from, settings.smtp_from, subject
    msg["Date"], msg["Message-ID"] = formatdate(localtime=False), make_msgid()
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)
    context = ssl.create_default_context()
    if settings.smtp_security == "ssl":
        server = smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=20, context=context)
    else:
        server = smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=20)
    with server:
        if settings.smtp_security == "starttls":
            server.starttls(context=context)
        if settings.smtp_username and settings.smtp_security in ("starttls", "ssl"):
            server.login(settings.smtp_username, settings.smtp_password)
        server.send_message(msg, from_addr=settings.smtp_from, to_addrs=to)


def alert_admins(conn: sqlite3.Connection, kind: str, subject: str, body: str, to: list[str] | None = None) -> bool:
    """Queue an alert. True if it was queued (email is set up and there is somebody to send it to)."""
    to = to if to is not None else recipients(conn)
    if not enabled() or not to:
        return False
    footer = f"\n\n-- \nSent automatically by Company Brain at {settings.company_name}."
    if settings.public_url:
        footer += f" Admin screen: {settings.public_url}"
    conn.execute("INSERT INTO mail_outbox (kind, recipients, subject, body, created_at) VALUES (?, ?, ?, ?, ?)",
                 (kind, json.dumps(to), f"[Company Brain] {subject}"[:200], body + footer, time.time()))
    conn.commit()
    _wake.set()
    return True


def flush(conn: sqlite3.Connection) -> int:
    """Send what is due. Returns how many alerts are still waiting."""
    now = time.time()
    for row in conn.execute("SELECT * FROM mail_outbox WHERE state = 'queued' AND next_attempt_at <= ? ORDER BY id LIMIT 20", (now,)).fetchall():
        to = json.loads(row["recipients"])
        try:
            deliver(to, row["subject"], row["body"])
        except Exception as exc:
            why = f"{type(exc).__name__}: {str(exc)[:160]}"
            if now - row["created_at"] > KEEP_TRYING_HOURS * 3600:
                conn.execute("UPDATE mail_outbox SET state = 'failed', attempts = attempts + 1, last_error = ? WHERE id = ?", (why, row["id"]))
                audit.log(conn, None, "admin_alert_abandoned", kind=row["kind"], reason=why)
            else:
                wait = RETRY_MINUTES[min(row["attempts"], len(RETRY_MINUTES) - 1)] * 60
                conn.execute("UPDATE mail_outbox SET attempts = attempts + 1, next_attempt_at = ?, last_error = ? WHERE id = ?", (now + wait, why, row["id"]))
            conn.commit()
            continue
        conn.execute("UPDATE mail_outbox SET state = 'sent', attempts = attempts + 1, last_error = '' WHERE id = ?", (row["id"],))
        audit.log(conn, None, "admin_alert_sent", kind=row["kind"], recipients=len(to))
    conn.execute("DELETE FROM mail_outbox WHERE created_at < ?", (now - 30 * 86400,))
    conn.commit()
    return conn.execute("SELECT COUNT(*) AS n FROM mail_outbox WHERE state = 'queued'").fetchone()["n"]


def status(conn: sqlite3.Connection) -> dict:
    waiting = conn.execute("SELECT COUNT(*) AS n, MAX(last_error) AS why FROM mail_outbox WHERE state = 'queued'").fetchone()
    return {"enabled": enabled(), "recipients": len(recipients(conn)), "waiting": waiting["n"], "last_error": waiting["why"] or ""}


def start_worker() -> None:
    global _worker
    if not enabled() or _worker is not None:
        return
    _stop.clear()

    def loop() -> None:
        conn = db.connect()
        try:
            while not _stop.is_set():
                _wake.clear()
                try:
                    flush(conn)
                except Exception:
                    log.exception("Could not send alert emails")
                _wake.wait(30)
        finally:
            conn.close()

    _worker = threading.Thread(target=loop, daemon=True, name="alert-mail")
    _worker.start()


def stop_worker() -> None:
    global _worker
    _stop.set()
    _wake.set()
    _worker = None
