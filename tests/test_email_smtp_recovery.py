"""Protocol-level email recovery tests against disposable PostgreSQL and loopback SMTP."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import os
import socket
from socketserver import StreamRequestHandler, ThreadingTCPServer
import subprocess
import sys
from threading import Lock, Thread

import pytest
from sqlalchemy import create_engine, func, select, text, update
from sqlalchemy.exc import DBAPIError

from automation import email_worker as mail
from backend.database.email_notifications import EmailNotification
from backend.services.lead_service import _persist_confirmation
from test_email_worker import commit_task, concurrent, confirm, counts, expire, mail_db, notification, postgres


class FaultSMTPServer(ThreadingTCPServer):
    daemon_threads = True

    def __init__(self, replies):
        self.replies = deque(replies)
        self.connections = 0
        self.submitted = []
        self.accepted = []
        self.lock = Lock()
        super().__init__(("127.0.0.1", 0), SMTPSession)

    def received(self, body):
        with self.lock:
            self.submitted.append(body)
            reply = self.replies.popleft() if self.replies else "unexpected"
            if reply in ("accept", "drop", "malformed", "positive-prefix", "oversized"):
                self.accepted.append(body)
            return reply


class SMTPSession(StreamRequestHandler):
    def send_line(self, line):
        self.wfile.write(line + b"\r\n")

    def handle(self):
        with self.server.lock:
            self.server.connections += 1
        self.send_line(b"220 isolated SMTP test")
        known = {b"EHLO": b"250 loopback", b"MAIL": b"250 sender", b"RCPT": b"250 recipient"}
        while command := self.rfile.readline():
            verb = command.split()[0].upper()
            if verb == b"DATA":
                self.send_line(b"354 send message")
                message = []
                while line := self.rfile.readline():
                    if line == b".\r\n":
                        break
                    message.append(line)
                else:
                    return
                reply = self.server.received(b"".join(message))
                if reply == "drop":
                    return  # Store the message, then close before emitting the final reply.
                self.send_line({
                    "accept": b"250 queued",
                    "temporary": b"451 temporary rejection",
                    "permanent": b"550 permanent rejection",
                    "malformed": b"invalid final reply",
                    "positive-prefix": b"250oops",
                    "oversized": b"250 " + b"x" * 8192,
                    "unexpected": b"554 unexpected duplicate submission",
                }[reply])
            else:
                self.send_line(known.get(verb, b"500 unsupported command"))


@contextmanager
def smtp(replies):
    with FaultSMTPServer(replies) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)


def business_snapshot(db):
    with db.connect() as conn:
        return tuple(conn.execute(text("""
            SELECT l.lead_id, e.event_id, e.delivery_status, t.task_id, t.status
            FROM leads l JOIN outbox_events e ON e.aggregate_id = l.lead_id
                         JOIN follow_up_tasks t USING (event_id)
            ORDER BY l.lead_id
        """)).all())


@pytest.fixture
def workflow(mail_db):
    db, settings = mail_db
    lead, request = confirm(db)
    assert mail.discover(db, settings) == 0
    commit_task(db, lead)
    snapshot = business_snapshot(db)
    assert len(snapshot) == 1
    yield db, settings
    assert str(_persist_confirmation(db, request).lead_id) == lead
    commit_task(db, lead)  # The database half of the n8n ACK is still idempotent.
    assert business_snapshot(db) == snapshot
    assert counts(db) == (1, 1, 1)


def due(db):
    with db.begin() as conn:
        conn.execute(update(EmailNotification).where(EmailNotification.status == "RETRY")
                     .values(next_attempt_at=func.clock_timestamp()))


def assert_restart_is_idle(db, settings):
    engine = create_engine(db.url)
    try:
        assert not mail.run_once(engine, settings)
        assert not mail.run_once(engine, settings)
    finally:
        engine.dispose()


def report(label, db, server, expected):
    row = notification(db)
    actual = row.status, row.attempts, server.connections, len(server.submitted), len(server.accepted)
    assert actual == expected
    assert counts(db) == (1, 1, 1) and len(business_snapshot(db)) == 1
    print(f"{label}: state={actual[0]}, claims={actual[1]}, SMTP sessions={actual[2]}, "
          f"DATA submissions={actual[3]}, accepted={actual[4]}, leads=1, tasks=1")


@postgres
def test_connection_refused_recovers_without_prior_submission(workflow):
    db, settings = workflow
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        assert mail.run_once(db, replace(settings, host="127.0.0.1", port=closed.getsockname()[1]))
    row = notification(db)
    assert (row.status, row.attempts, row.last_error) == ("RETRY", 1, "SMTP_CONNECTION_ERROR")
    with smtp(["accept"]) as server:
        settings = replace(settings, host="127.0.0.1", port=server.server_address[1])
        assert not mail.run_once(db, settings)  # The scheduled backoff has not elapsed.
        due(db)
        assert mail.run_once(db, settings)
        assert_restart_is_idle(db, settings)
        report("connection refused then recovered", db, server, ("ACCEPTED", 2, 1, 1, 1))


@postgres
@pytest.mark.parametrize(("responses", "expected", "label"), [
    (["temporary", "accept"], ("ACCEPTED", 2, 2, 2, 1), "451 then 250"),
    (["permanent"], ("FAILED", 1, 1, 1, 0), "550 rejection"),
    (["temporary"] * 3, ("FAILED", 3, 3, 3, 0), "retry budget exhausted"),
    (["drop"], ("UNKNOWN", 1, 1, 1, 1), "stored then disconnected before final reply"),
    (["malformed"], ("UNKNOWN", 1, 1, 1, 1), "stored then malformed final reply"),
    (["positive-prefix"], ("UNKNOWN", 1, 1, 1, 1), "stored then malformed 250 prefix"),
    (["oversized"], ("UNKNOWN", 1, 1, 1, 1), "stored then oversized final reply"),
])
def test_real_smtp_final_response_classification(workflow, responses, expected, label):
    db, settings = workflow
    with smtp(responses) as server:
        settings = replace(settings, host="127.0.0.1", port=server.server_address[1])
        for index in range(len(responses)):
            assert mail.run_once(db, settings)
            if index + 1 < len(responses):
                assert notification(db).status == "RETRY"
                assert not mail.run_once(db, settings)
                due(db)  # Advance the persisted test schedule without sleeping.
        row = notification(db)
        assert (row.accepted_at is not None) == (row.status == "ACCEPTED")
        assert_restart_is_idle(db, settings)
        report(label, db, server, expected)


CRASH = """
from automation import email_worker as mail
from sqlalchemy import create_engine
from datetime import datetime
import os, sys

db = create_engine(os.environ['P6_TEST_DATABASE_URL'])
settings = mail.Settings(datetime.fromisoformat(sys.argv[1]), 'agent@example.test', 'staff@example.test')
claim = mail.claim_next(db, settings)
assert claim is not None
if sys.argv[2] == 'SENDING':
    assert mail.mark_sending(db, claim)
os._exit(93)
"""


@postgres
@pytest.mark.parametrize("phase", ["CLAIMED", "SENDING"])
def test_process_crash_and_competing_recovery(workflow, phase):
    db, settings = workflow
    assert mail.discover(db, settings) == 1
    result = subprocess.run(
        [sys.executable, "-c", CRASH, settings.activation.isoformat(), phase],
        env={**os.environ, "P6_TEST_DATABASE_URL": db.url.render_as_string(hide_password=False)}, timeout=30,
    )
    assert result.returncode == 93
    old = notification(db)
    assert old.status == phase
    expire(db)
    with smtp(["accept"]) as server:
        settings = replace(settings, host="127.0.0.1", port=server.server_address[1])

        def recover_and_claim():
            mail.recover(db, settings)
            return mail.claim_next(db, settings)

        claims = [c for c in concurrent(recover_and_claim) if c is not None]
        if phase == "CLAIMED":
            assert len(claims) == 1
            claim = claims[0]
            stale = replace(claim, token=old.claim_token)
            assert not mail.mark_sending(db, stale)
            assert not mail.finish(db, settings, stale, "CLAIMED", "FAILED")
            mail.deliver(db, settings, claim)
            expected = ("ACCEPTED", 2, 1, 1, 1)
        else:
            assert not claims
            assert notification(db).last_error == "SUBMISSION_LEASE_EXPIRED"
            expected = ("UNKNOWN", 1, 0, 0, 0)
        assert_restart_is_idle(db, settings)
        report(f"process exited in {phase}", db, server, expected)


@postgres
def test_smtp_accepted_but_database_rejects_final_state(workflow):
    db, settings = workflow
    with db.begin() as conn:
        conn.exec_driver_sql("""
            CREATE FUNCTION p604_fail_acceptance() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.status = 'ACCEPTED' THEN RAISE EXCEPTION 'synthetic acceptance write fault'; END IF;
                RETURN NEW;
            END $$;
            CREATE TRIGGER p604_fail_acceptance BEFORE UPDATE ON email_notifications
            FOR EACH ROW EXECUTE FUNCTION p604_fail_acceptance();
        """)
    try:
        with smtp(["accept"]) as server:
            settings = replace(settings, host="127.0.0.1", port=server.server_address[1])
            with pytest.raises(DBAPIError, match="synthetic acceptance write fault"):
                mail.run_once(db, settings)
            assert notification(db).status == "SENDING"
            assert len(server.accepted) == 1
            expire(db)
            assert_restart_is_idle(db, settings)
            assert notification(db).last_error == "SUBMISSION_LEASE_EXPIRED"
            report("250 then PostgreSQL acceptance write rejected", db, server, ("UNKNOWN", 1, 1, 1, 1))
    finally:
        with db.begin() as conn:
            conn.exec_driver_sql("DROP TRIGGER p604_fail_acceptance ON email_notifications; "
                                 "DROP FUNCTION p604_fail_acceptance()")


@postgres
def test_restart_keeps_accepted_and_unknown_terminal(mail_db):
    db, settings = mail_db
    for _ in range(2):
        lead, _ = confirm(db)
        commit_task(db, lead)
    before = business_snapshot(db)
    with smtp(["accept", "drop"]) as server:
        settings = replace(settings, host="127.0.0.1", port=server.server_address[1])
        assert mail.run_once(db, settings) and mail.run_once(db, settings)
        assert_restart_is_idle(db, settings)
        with db.connect() as conn:
            states = conn.execute(select(EmailNotification.status, EmailNotification.attempts)
                                  .order_by(EmailNotification.status)).all()
        assert states == [("ACCEPTED", 1), ("UNKNOWN", 1)]
        assert server.connections == len(server.submitted) == len(server.accepted) == 2
        assert counts(db) == (2, 2, 2) and business_snapshot(db) == before
        print("mixed restart: ACCEPTED/UNKNOWN unchanged; claims=2, SMTP sessions=2, accepted=2, leads=2, tasks=2")
