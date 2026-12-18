"""Alert emails: sent once when the comparison-host warning appears, stored and retried, to administrators only."""
import dataclasses
import socket
import socketserver
import threading

import pytest

from app import config, federation, mailer


@pytest.fixture()
def mail(conn, monkeypatch):
    monkeypatch.setattr(mailer, "settings", dataclasses.replace(config.settings, smtp_host="smtp.test", smtp_from="brain@acme.test",
                                                                public_url="https://brain.acme.test"))
    box = {"sent": [], "fail": 0}

    def deliver(to, subject, body):
        if box["fail"] > 0:
            box["fail"] -= 1
            raise OSError("mail server unreachable")
        box["sent"].append((to, subject, body))

    monkeypatch.setattr(mailer, "deliver", deliver)
    monkeypatch.setattr(federation, "_witnesses", lambda conn, url: [("check.acme.test", 443)])
    box["reachable"] = False
    monkeypatch.setattr(federation, "_knock", lambda places, first_is_enough: {p: box["reachable"] for p in places})
    conn.execute("DELETE FROM audit_log WHERE action LIKE 'network_check%'")
    conn.execute("DELETE FROM mail_outbox")
    conn.commit()
    yield box
    conn.execute("DELETE FROM audit_log WHERE action LIKE 'network_check%'")
    conn.execute("DELETE FROM mail_outbox")
    conn.commit()


def later(conn, minutes=11):
    """Time passes: the last check is no longer recent, and queued mail is due."""
    conn.execute("UPDATE audit_log SET ts = datetime(ts, ?) WHERE action LIKE 'network_check%'", (f"-{minutes} minutes",))
    conn.execute("UPDATE mail_outbox SET next_attempt_at = 0")
    conn.commit()
    federation.reset_breakers()


def queued(conn):
    return [dict(r) for r in conn.execute("SELECT * FROM mail_outbox ORDER BY id")]


def test_admins_are_emailed_once_when_the_warning_appears(conn, mail, who):
    assert federation._cut_off(conn, "https://partner.test")              # a partner got no answer, and nobody else did either
    [row] = queued(conn)
    assert row["state"] == "queued" and "admin@acme.test" in row["recipients"] and "erin@acme.test" not in row["recipients"]
    mail["fail"] = 1                                                       # our network is down, so the mail server is too
    assert mailer.flush(conn) == 1 and mail["sent"] == []
    assert mailer.flush(conn) == 1 and queued(conn)[0]["attempts"] == 1    # waits its turn
    later(conn, 0)
    assert mailer.flush(conn) == 0
    [(to, subject, body)] = mail["sent"]
    assert to == ["admin@acme.test"] and subject == "[Company Brain] None of the network comparison hosts could be reached"
    assert "check.acme.test:443" in body and "Test these hosts now" in body and "https://brain.acme.test" in body
    # It keeps failing: recorded again in the audit log, but no second email while the warning is showing.
    later(conn)
    assert federation._cut_off(conn, "https://partner.test")
    later(conn)
    federation.network_check_now(conn)
    assert conn.execute("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'network_check_all_unreachable'").fetchone()["n"] == 3
    assert len(queued(conn)) == 1
    # It clears, and later comes back: that is a new warning, so a new email.
    mail["reachable"] = True
    federation.network_check_now(conn)
    assert federation.network_check_status(conn)["warning"] is None and len(queued(conn)) == 1
    mail["reachable"] = False
    later(conn)
    federation.network_check_now(conn)
    mailer.flush(conn)
    assert len(mail["sent"]) == 2
    assert conn.execute("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'admin_alert_sent'").fetchone()["n"] >= 2


def test_who_gets_alerts_and_what_happens_when_mail_cannot_be_sent(conn, mail, who, client, login, monkeypatch):
    # Listed addresses replace "every active administrator"; a switched-off administrator gets nothing.
    assert mailer.recipients(conn) == ["admin@acme.test"]
    conn.execute("UPDATE users SET active = 0 WHERE email = 'admin@acme.test'")
    try:
        assert mailer.recipients(conn) == [] and not mailer.alert_admins(conn, "t", "s", "b")
    finally:
        conn.execute("UPDATE users SET active = 1 WHERE email = 'admin@acme.test'")
        conn.commit()
    monkeypatch.setattr(mailer, "settings", dataclasses.replace(mailer.settings, alert_emails=("ops@acme.test",)))
    assert mailer.recipients(conn) == ["ops@acme.test"]
    # Given up after a day, and that is recorded.
    assert mailer.alert_admins(conn, "t", "subject", "body")
    mail["fail"] = 99
    mailer.flush(conn)
    conn.execute("UPDATE mail_outbox SET created_at = created_at - ?, next_attempt_at = 0", (25 * 3600,))
    conn.commit()
    assert mailer.flush(conn) == 0 and queued(conn)[0]["state"] == "failed" and mail["sent"] == []
    assert conn.execute("SELECT COUNT(*) AS n FROM audit_log WHERE action = 'admin_alert_abandoned'").fetchone()["n"] >= 1
    # The Admin screen says where alerts go; the test button mails only the administrator who pressed it.
    mail["fail"] = 0
    s = client.get("/api/admin/federation", headers=login("admin")).json()["alerts"]
    assert s["enabled"] and s["recipients"] == 1
    assert client.post("/api/admin/alerts/test", headers=login("erin")).status_code == 403
    assert client.post("/api/admin/alerts/test", headers=login("admin")).json() == {"sent_to": "admin@acme.test"}
    assert mail["sent"][-1][0] == ["admin@acme.test"]
    mail["fail"] = 1
    assert client.post("/api/admin/alerts/test", headers=login("admin")).status_code == 502
    # Off: nothing is queued and the test button says why.
    monkeypatch.setattr(mailer, "settings", dataclasses.replace(mailer.settings, smtp_host=""))
    before = len(queued(conn))
    assert not mailer.alert_admins(conn, "t", "s", "b") and len(queued(conn)) == before
    assert client.post("/api/admin/alerts/test", headers=login("admin")).status_code == 400
    assert client.get("/api/admin/federation", headers=login("admin")).json()["alerts"]["enabled"] is False


class Smtp(socketserver.StreamRequestHandler):
    """Just enough of a mail server to receive one message and record what it was told."""

    def handle(self):
        seen = self.server.seen
        self.wfile.write(b"220 test ESMTP\r\n")
        while True:
            line = self.rfile.readline().decode(errors="replace").strip()
            if not line:
                return
            verb = line.split(" ")[0].upper()
            seen["verbs"].append(verb)
            if verb == "EHLO":
                self.wfile.write(b"250-test\r\n250 AUTH PLAIN LOGIN\r\n")
            elif verb == "RCPT":
                seen["to"].append(line.split(":", 1)[1].strip(" <>"))
                self.wfile.write(b"250 ok\r\n")
            elif verb == "DATA":
                self.wfile.write(b"354 go on\r\n")
                data = b""
                while not data.endswith(b"\r\n.\r\n"):
                    data += self.rfile.readline()
                seen["data"] = data.decode()
                self.wfile.write(b"250 queued\r\n")
            elif verb == "QUIT":
                self.wfile.write(b"221 bye\r\n")
                return
            else:
                self.wfile.write(b"250 ok\r\n")


def test_the_real_sending_code_against_a_local_mail_server(monkeypatch):
    server = socketserver.TCPServer(("127.0.0.1", 0), Smtp)
    server.seen = {"verbs": [], "to": [], "data": ""}
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        monkeypatch.setattr(mailer, "settings", dataclasses.replace(
            config.settings, smtp_host="127.0.0.1", smtp_port=server.server_address[1], smtp_security="none", smtp_from="brain@acme.test",
            smtp_username="brain", smtp_password="not-a-real-password"))
        mailer.deliver(["a@acme.test", "b@acme.test"], "[Company Brain] Test", "Line one.\nLine two.")
        seen = server.seen
        assert seen["to"] == ["a@acme.test", "b@acme.test"]
        assert "AUTH" not in seen["verbs"]                                   # no password over an unencrypted connection, even though the server offers it
        assert "Subject: [Company Brain] Test" in seen["data"] and "Line two." in seen["data"] and "Auto-Submitted: auto-generated" in seen["data"]
        assert "a@acme.test" not in seen["data"] and "b@acme.test" not in seen["data"]      # recipients are not written into the message
        # Encryption asked for and not offered: refuse rather than send in the clear.
        monkeypatch.setattr(mailer, "settings", dataclasses.replace(mailer.settings, smtp_security="starttls"))
        with pytest.raises(Exception):
            mailer.deliver(["a@acme.test"], "s", "b")
    finally:
        server.shutdown()
        server.server_close()
    assert isinstance(socket.gethostname(), str)
