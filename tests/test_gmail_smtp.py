"""Gmail mode safety tests using only a loopback STARTTLS SMTP server."""

from contextlib import contextmanager
from dataclasses import replace
from socketserver import StreamRequestHandler, TCPServer
import ssl
import subprocess
from threading import Thread
from uuid import uuid4

import pytest
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from automation import email_worker as mail
from backend.database.email_notifications import EmailNotification
from backend.database.lead_operations_models import OutboxEventRecord
from test_email_worker import commit_task, confirm, mail_db, postgres

SENDER = "p6-sender-test@gmail.com"
RECIPIENT = "p6-inbox-test@gmail.com"
PASSWORD = "SampleFakePass12"


@pytest.fixture
def config(monkeypatch, tmp_path):
    secret = tmp_path / "synthetic-app-password"
    secret.write_text(PASSWORD, encoding="ascii")
    for key, value in {
        "EMAIL_NOTIFICATIONS_ENABLED": "1",
        "EMAIL_ACTIVATION_UTC": "2026-12-02T00:00:00Z",
        "EMAIL_SMTP_MODE": "gmail-test",
        "EMAIL_GMAIL_LIVE_TEST": "1",
        "EMAIL_SENDER": SENDER,
        "EMAIL_RECIPIENT": RECIPIENT,
        "EMAIL_GMAIL_TEST_ALLOWLIST": RECIPIENT,
        "EMAIL_GMAIL_TEST_EVENT_ID": str(uuid4()),
        "EMAIL_GMAIL_APP_PASSWORD_FILE": str(secret),
    }.items():
        monkeypatch.setenv(key, value)
    return secret


def test_default_is_mailpit_and_never_reads_gmail_file(config, monkeypatch):
    monkeypatch.delenv("EMAIL_SMTP_MODE")
    monkeypatch.setenv("EMAIL_SENDER", "agent@example.test")
    monkeypatch.setenv("EMAIL_RECIPIENT", "staff@example.test")
    config.unlink()
    settings = mail.Settings.from_env()
    assert (settings.gmail, settings.host, settings.port) == (None, "mailpit", 1025)


@pytest.mark.parametrize(("variable", "value"), [
    ("EMAIL_GMAIL_LIVE_TEST", "0"),
    ("EMAIL_GMAIL_TEST_ALLOWLIST", ""),
    ("EMAIL_RECIPIENT", "not-allowed@gmail.com"),
    ("EMAIL_GMAIL_TEST_EVENT_ID", "invalid"),
    ("EMAIL_GMAIL_APP_PASSWORD_FILE", "/nonexistent-gmail-password"),
])
def test_gmail_rejects_incomplete_or_unapproved_configuration(config, monkeypatch, variable, value):
    monkeypatch.setenv(variable, value)
    with pytest.raises(ValueError) as exc:
        mail.Settings.from_env()
    assert PASSWORD not in str(exc.value)


def test_gmail_bad_password_does_not_open_database(config, monkeypatch, caplog):
    config.write_text("invalid-secret")
    monkeypatch.setattr(mail, "create_engine", lambda *_a, **_k: pytest.fail("Opened DB"))
    assert mail.main(["--once"]) == 1
    assert "invalid-secret" not in caplog.text


def test_gmail_requires_isolated_database_and_one_shot(config, monkeypatch, caplog):
    settings = mail.Settings.from_env()
    assert (settings.host, settings.port) == ("smtp.gmail.com", 587)
    assert PASSWORD not in repr(settings)
    monkeypatch.setattr(mail, "create_engine", lambda *_a, **_k: pytest.fail("Opened DB"))
    monkeypatch.setenv("EMAIL_DATABASE_URL", "postgresql+psycopg://property_email_worker@postgres/normal_db")
    assert mail.main(["--once"]) == 1
    monkeypatch.setenv("EMAIL_DATABASE_URL", "postgresql+psycopg://property_email_worker@postgres/property_agent_gmail_test")
    assert mail.main([]) == 1
    assert PASSWORD not in caplog.text


def make_gmail(db, settings, lead):
    with db.connect() as connection:
        event = connection.scalar(select(OutboxEventRecord.event_id).where(OutboxEventRecord.aggregate_id == lead))
    return replace(settings, sender=SENDER, recipient=RECIPIENT, gmail=mail.GmailTest(event, PASSWORD))


@postgres
def test_gmail_does_not_discover_historical_or_reuse_mailpit_rows(mail_db):
    db, settings = mail_db
    historical, _ = confirm(db)
    commit_task(db, historical)
    with db.begin() as connection:
        connection.execute(update(OutboxEventRecord).where(OutboxEventRecord.aggregate_id == historical)
                           .values(created_at=settings.activation.replace(year=settings.activation.year - 1)))
    assert mail.discover(db, make_gmail(db, settings, historical)) == 0
    lead, _ = confirm(db)
    commit_task(db, lead)
    assert mail.discover(db, settings) == 1
    gmail = make_gmail(db, settings, lead)
    assert mail.discover(db, gmail) == 0
    assert mail.claim_next(db, gmail) is None
    fresh, _ = confirm(db)
    assert mail.discover(db, make_gmail(db, settings, fresh)) == 0
    commit_task(db, fresh)
    gmail = make_gmail(db, settings, fresh)
    assert mail.discover(db, gmail) == 1
    assert mail.discover(db, gmail) == 0
    claim = mail.claim_next(db, gmail)
    assert claim.lead_id == fresh and claim.template_version == mail.GMAIL_TEMPLATE_VERSION
    with pytest.raises(ValueError):
        mail.make_message(replace(claim, recipient="unapproved@gmail.com"), gmail)
    assert mail.claim_next(db, settings).lead_id == lead


@pytest.fixture(scope="module")
def certificates(tmp_path_factory):
    root = tmp_path_factory.mktemp("gmail-loopback-certs")
    cert, key = root / "cert.pem", root / "key.pem"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost",
                    "-out", str(cert), "-keyout", str(key)], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return cert, context


class LoopbackSession(StreamRequestHandler):
    def handle(self):
        tls = False
        self.wfile.write(b"220 loopback SMTP test\r\n")
        while command := self.rfile.readline():
            verb = command.split()[0].upper()
            if verb == b"EHLO":
                extension = b"STARTTLS" if self.server.offer_tls and not tls else b"AUTH PLAIN"
                message = b"250-loopback\r\n250 " + extension + b"\r\n"
            elif verb == b"STARTTLS":
                self.wfile.write(b"220 Begin TLS\r\n")
                try:
                    conn = self.server.tls.wrap_socket(self.connection, server_side=True)
                except ssl.SSLError:
                    return
                self.rfile.close()
                self.wfile.close()
                self.request = conn
                self.setup()
                tls = True
                continue
            elif verb == b"AUTH":
                self.server.auth_over_tls.append(tls)
                message = self.server.auth_reply
            elif verb in (b"MAIL", b"RCPT"):
                message = b"250 OK\r\n"
            elif verb == b"DATA":
                self.wfile.write(b"354 End with dot\r\n")
                body = []
                for line in self.rfile:
                    if line == b".\r\n":
                        self.server.messages.append(b"".join(body))
                        break
                    body.append(line)
                message = b"250 accepted\r\n"
            else:
                message = b"500 unsupported\r\n"
            self.wfile.write(message)


@contextmanager
def smtp_server(context, offer_tls, auth_reply):
    with TCPServer(("127.0.0.1", 0), LoopbackSession) as server:
        server.tls, server.offer_tls, server.auth_reply = context, offer_tls, auth_reply
        server.auth_over_tls, server.messages = [], []
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


@postgres
@pytest.mark.parametrize(("scenario", "expected", "error"), [
    ("trusted", "ACCEPTED", None),
    ("no-starttls", "FAILED", "SMTP_TLS_ERROR"),
    ("untrusted", "FAILED", "SMTP_TLS_ERROR"),
    ("wrong-host", "FAILED", "SMTP_TLS_ERROR"),
    ("bad-auth", "FAILED", "SMTP_AUTH_ERROR"),
    ("auth-temporary", "RETRY", "SMTP_AUTH_ERROR"),
])
def test_real_loopback_starttls_authentication_and_delivery(mail_db, certificates, monkeypatch, caplog,
                                                         scenario, expected, error):
    db, settings = mail_db
    lead, _ = confirm(db)
    commit_task(db, lead)
    settings = make_gmail(db, settings, lead)
    cert, tls = certificates
    if scenario != "untrusted":
        original = ssl.create_default_context
        monkeypatch.setattr(mail.ssl, "create_default_context", lambda: original(cafile=str(cert)))
    reply = {
        "bad-auth": f"535 denied {PASSWORD}\r\n".encode(),
        "auth-temporary": b"454 temporary authentication issue\r\n",
    }.get(scenario, b"235 authenticated\r\n")
    with smtp_server(tls, scenario != "no-starttls", reply) as server:
        settings = replace(settings, host="127.0.0.1" if scenario == "wrong-host" else "localhost",
                           port=server.server_address[1])
        assert mail.run_once(db, settings)
        with Session(db) as session:
            row = session.scalars(select(EmailNotification)).one()
            assert (row.status, row.last_error) == (expected, error)
        authenticated = scenario in ("trusted", "bad-auth", "auth-temporary")
        assert server.auth_over_tls == ([True] if authenticated else [])
        assert len(server.messages) == int(scenario == "trusted")
        if server.messages:
            body = server.messages[0]
            assert b"[AI Property Agent test]" in body
            assert lead.encode() in body and b"Synthetic private message" not in body
        assert PASSWORD not in caplog.text
