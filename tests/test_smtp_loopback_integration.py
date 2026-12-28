"""Controlled SMTP wire-protocol integration test using a local loopback SMTP server.

Never contacts external mail servers or sends messages to real recipients.
"""

from __future__ import annotations

import logging
import socket
import threading
from email import message_from_string
from typing import List, Tuple

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base
from email_notifications.email_service import EmailService
from services.notification_service import NotificationService


class _LoopbackSMTPServer:
    """Minimal RFC 5321 loopback server supporting EHLO, AUTH LOGIN, MAIL, RCPT, DATA, QUIT."""

    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.sock.settimeout(0.5)
        self.port = self.sock.getsockname()[1]
        self.messages: List[Tuple[str, List[str], str]] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self.fail_auth = False

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=3)
        self.sock.close()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _addr = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            with conn:
                conn.settimeout(5)
                self._handle_client(conn)

    def _handle_client(self, conn: socket.socket) -> None:
        f = conn.makefile("r", encoding="utf-8", newline="\r\n")
        conn.sendall(b"220 loopback.local ESMTP ready\r\n")
        mail_from = ""
        rcpt_to: List[str] = []
        while True:
            line = f.readline()
            if not line:
                break
            cmd = line.strip()
            upper = cmd.upper()
            if upper.startswith("EHLO") or upper.startswith("HELO"):
                conn.sendall(b"250-loopback.local\r\n250 AUTH PLAIN LOGIN\r\n")
            elif upper.startswith("AUTH PLAIN"):
                if self.fail_auth:
                    conn.sendall(b"535 5.7.8 Authentication credentials invalid\r\n")
                else:
                    conn.sendall(b"235 2.7.0 Authentication successful\r\n")
            elif upper.startswith("AUTH LOGIN"):
                conn.sendall(b"334 VXNlcm5hbWU6\r\n")
                f.readline()
                conn.sendall(b"334 UGFzc3dvcmQ6\r\n")
                f.readline()
                if self.fail_auth:
                    conn.sendall(b"535 5.7.8 Authentication credentials invalid\r\n")
                else:
                    conn.sendall(b"235 2.7.0 Authentication successful\r\n")
            elif upper.startswith("MAIL FROM:"):
                mail_from = cmd[10:].strip()
                rcpt_to = []
                conn.sendall(b"250 OK\r\n")
            elif upper.startswith("RCPT TO:"):
                rcpt_to.append(cmd[8:].strip())
                conn.sendall(b"250 OK\r\n")
            elif upper == "DATA":
                conn.sendall(b"354 End data with <CR><LF>.<CR><LF>\r\n")
                data_lines: List[str] = []
                while True:
                    dl = f.readline()
                    if not dl or dl.strip() == ".":
                        break
                    data_lines.append(dl)
                self.messages.append((mail_from, list(rcpt_to), "".join(data_lines)))
                conn.sendall(b"250 2.0.0 Queued\r\n")
            elif upper == "QUIT":
                conn.sendall(b"221 Bye\r\n")
                break
            else:
                conn.sendall(b"250 OK\r\n")


def test_email_smtp_loopback_consolidated_delivery_auth_failure_and_secret_safety(tmp_path, caplog):
    """End-to-end SMTP wire test: consolidated mail, duplicate skip, auth failure, no secret logs."""
    caplog.set_level(logging.DEBUG)
    secret_pw = "SuperSecretAppPassword!XYZ"
    srv = _LoopbackSMTPServer()
    srv.start()
    try:
        engine = create_engine(f"sqlite:///{tmp_path / 'smtp_loopback.db'}", future=True)
        Base.metadata.create_all(engine)
        Session = sessionmaker(bind=engine, future=True)

        email_svc = EmailService(
            smtp_server="127.0.0.1",
            smtp_port=srv.port,
            email_username="sender@example.org",
            email_password=secret_pw,
            smtp_use_tls=False,
            smtp_timeout=5,
            smtp_fallback_port=None,
        )
        notif = NotificationService(
            email_service=email_svc,
            default_recipients=["qa-test@example.org"],
        )

        with Session() as db:
            outbox = notif.enqueue_consolidated_outbox(
                db,
                run_id="run-smtp-wire-1",
                changed_tables=[
                    {"table_number": "016", "table_name": "HDI", "publication_title": "HDR 2026", "reporting_period": "2026"},
                    {"table_number": "108", "table_name": "CPI", "publication_title": "CPI Oct", "reporting_period": "Oct 2026"},
                    {"table_number": "016", "table_name": "HDI", "publication_title": "HDR 2026", "reporting_period": "2026"},
                ],
                failed_count=1,
            )
            res = notif.dispatch_outbox_entry(db, outbox)
            db.commit()

            assert res.sent == 1 and res.failed == 0
            assert outbox.status == "SENT"
            assert len(srv.messages) == 1

            raw_msg = srv.messages[0][2]
            parsed = message_from_string(raw_msg)
            assert "016" in parsed["Subject"] and "108" in parsed["Subject"]
            assert "sha256" not in raw_msg.lower()

            # Re-dispatching already-SENT outbox must send NO duplicate
            dup = notif.dispatch_outbox_entry(db, outbox)
            assert dup.duplicate_skipped is True
            assert len(srv.messages) == 1

            # Auth failure on a fresh connection must NOT mark SENT
            email_svc.disconnect()
            srv.fail_auth = True
            fail_outbox = notif.enqueue_consolidated_outbox(
                db,
                run_id="run-smtp-wire-fail",
                changed_tables=[{"table_number": "042", "table_name": "WSS"}],
                failed_count=0,
            )
            fail_res = notif.dispatch_outbox_entry(db, fail_outbox)
            db.commit()
            assert fail_res.sent == 0 and fail_res.failed == 1
            assert fail_outbox.status == "PENDING"
            assert fail_outbox.retry_count == 1
            assert len(srv.messages) == 1

        engine.dispose()
        assert secret_pw not in caplog.text
    finally:
        srv.stop()
