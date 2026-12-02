from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from threading import Barrier
from uuid import uuid4

import os
import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from automation import email_worker as mail
from backend.database.email_notifications import EmailNotification
from backend.database.lead_models import LeadRecord
from backend.database.lead_operations_models import OutboxEventRecord
from backend.schemas.lead import LeadConfirmRequest
from backend.services.lead_service import _persist_confirmation


def test_disabled_does_not_open_database(monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATIONS_ENABLED", "0")
    monkeypatch.setattr(mail, "create_engine", lambda *_args, **_kw: pytest.fail("Opened DB while disabled"))
    assert mail.main(["--once"]) == 0


@pytest.mark.parametrize("recipient", [
    "staff@customer.com", "staff@example.test,other@example.test", "Staff <staff@example.test>",
    "staff@example.test\r\nBcc: external@example.test", "staff..demo@example.test", "",
])
def test_rejects_unauthorised_recipient(monkeypatch, recipient):
    monkeypatch.setenv("EMAIL_NOTIFICATIONS_ENABLED", "1")
    monkeypatch.setenv("EMAIL_ACTIVATION_UTC", "2026-12-02T00:00:00Z")
    monkeypatch.setenv("EMAIL_SENDER", "agent@example.test")
    monkeypatch.setenv("EMAIL_RECIPIENT", recipient)
    with pytest.raises(ValueError, match="synthetic mailboxes"):
        mail.Settings.from_env()


def test_activation_has_no_implicit_default(monkeypatch):
    monkeypatch.setenv("EMAIL_NOTIFICATIONS_ENABLED", "1")
    monkeypatch.setenv("EMAIL_SENDER", "agent@example.test")
    monkeypatch.setenv("EMAIL_RECIPIENT", "staff@example.test")
    monkeypatch.delenv("EMAIL_ACTIVATION_UTC", raising=False)
    with pytest.raises(ValueError, match="fixed UTC"):
        mail.Settings.from_env()
    monkeypatch.setenv("EMAIL_ACTIVATION_UTC", "2026-12-02T00:00:00+00:00")
    with pytest.raises(ValueError, match="fixed UTC"):
        mail.Settings.from_env()
    monkeypatch.setenv("EMAIL_ACTIVATION_UTC", "2026-12-02T00:00:00Z")
    assert mail.Settings.from_env() == mail.Settings.from_env()


postgres = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires isolated PostgreSQL")


@pytest.fixture
def mail_db(database):
    assert database.url.database.startswith("property_test_")
    with database.begin() as conn:
        conn.execute(text("TRUNCATE email_notifications, follow_up_tasks, lead_requests, outbox_events, leads"))
    return database, mail.Settings(datetime.now(timezone.utc), "agent@example.test", "staff@example.test")


def confirm(db):
    request = LeadConfirmRequest(
        property_id="P001", customer_name="Synthetic secret name", phone="0000000000",
        message="Synthetic private message", consent=True, idempotency_key=uuid4(),
    )
    lead = _persist_confirmation(db, request)
    return str(lead.lead_id), request


def commit_task(db, lead_id):
    with db.begin() as conn:
        event = conn.scalar(select(OutboxEventRecord.event_id).where(OutboxEventRecord.aggregate_id == lead_id))
        assert conn.scalar(
            text("SELECT public.process_lead_follow_up(:event, 'LeadCreated', :lead, 'P001')"),
            {"event": event, "lead": lead_id},
        ) == 200


def counts(db):
    with Session(db) as session:
        return tuple(session.scalar(select(func.count()).select_from(model))
                     for model in (LeadRecord, OutboxEventRecord, EmailNotification))


def notification(db):
    with Session(db) as session:
        return session.scalars(select(EmailNotification)).one()


@postgres
def test_discovery_filters_history_and_delivered_status_is_irrelevant(mail_db):
    db, settings = mail_db
    assert mail.discover(db, settings) == 0  # No confirmed lead.
    historical, _ = confirm(db)
    eligible, request = confirm(db)
    with db.begin() as conn:
        conn.execute(update(OutboxEventRecord).where(OutboxEventRecord.aggregate_id == historical)
                     .values(created_at=settings.activation - timedelta(seconds=1), delivery_status="FAILED"))
        conn.execute(update(OutboxEventRecord).where(OutboxEventRecord.aggregate_id == eligible)
                     .values(delivery_status="DELIVERED"))
    assert mail.discover(db, settings) == 0
    commit_task(db, historical)
    assert mail.discover(db, settings) == 0
    commit_task(db, eligible)
    assert str(_persist_confirmation(db, request).lead_id) == eligible
    assert mail.discover(db, settings) == 1
    assert mail.discover(db, replace(settings)) == 0
    assert notification(db).lead_id == eligible
    assert counts(db) == (2, 2, 1)


@postgres
def test_notification_becomes_eligible_only_after_task_commit(mail_db):
    db, settings = mail_db
    lead, _ = confirm(db)
    with db.begin() as task_transaction:
        event = task_transaction.scalar(select(OutboxEventRecord.event_id))
        result = task_transaction.scalar(
            text("SELECT public.process_lead_follow_up(:event, 'LeadCreated', :lead, 'P001')"),
            {"event": event, "lead": lead},
        )
        assert result == 200
        assert mail.discover(db, settings) == 0
    assert mail.discover(db, settings) == 1
    assert counts(db) == (1, 1, 1)


@postgres
def test_processed_events_cannot_starve_new_events(mail_db, monkeypatch):
    db, settings = mail_db
    monkeypatch.setattr(mail, "BATCH_SIZE", 2)
    delayed, _ = confirm(db)
    for _ in range(5):
        lead, _ = confirm(db)
        commit_task(db, lead)
    assert [mail.discover(db, settings) for _ in range(4)] == [2, 2, 1, 0]
    assert counts(db) == (6, 6, 5)
    commit_task(db, delayed)
    assert mail.discover(db, settings) == 1
    assert counts(db) == (6, 6, 6)


def concurrent(fn):
    barrier = Barrier(2)

    def synchronized():
        barrier.wait(timeout=10)
        return fn()

    with ThreadPoolExecutor(2) as executor:
        workers = [executor.submit(synchronized) for _ in range(2)]
        return [w.result(timeout=15) for w in workers]


@postgres
def test_concurrent_discovery_and_claim(mail_db):
    db, settings = mail_db
    lead, request = confirm(db)
    _persist_confirmation(db, request)
    assert mail.discover(db, settings) == 0
    concurrent(lambda: commit_task(db, lead))  # Same webhook effects, concurrently.
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM follow_up_tasks")) == 1
    assert sorted(concurrent(lambda: mail.discover(db, settings))) == [0, 1]
    assert sum(claim is not None for claim in concurrent(lambda: mail.claim_next(db, settings))) == 1
    assert counts(db) == (1, 1, 1)
    assert notification(db).attempts == 1


def expire(db):
    with db.begin() as conn:
        conn.execute(update(EmailNotification).values(
            lease_expires_at=func.clock_timestamp() - timedelta(seconds=1),
        ))


@postgres
def test_expired_claim_cannot_start_or_finish_and_retry_budget_is_enforced(mail_db):
    db, settings = mail_db
    settings = replace(settings, max_attempts=2)
    lead, _ = confirm(db)
    commit_task(db, lead)
    mail.discover(db, settings)
    old = mail.claim_next(db, settings)
    expire(db)
    assert not mail.mark_sending(db, old)
    current = mail.claim_next(db, settings)
    assert current.token != old.token and current.attempts == 2
    assert not mail.finish(db, settings, old, "CLAIMED", "FAILED")
    expire(db)
    mail.recover(db, settings)
    assert mail.claim_next(db, settings) is None
    assert (notification(db).status, notification(db).attempts) == ("FAILED", 2)


@postgres
def test_expired_submission_is_unknown_and_never_resent(mail_db):
    db, settings = mail_db
    lead, _ = confirm(db)
    commit_task(db, lead)
    mail.discover(db, settings)
    claim = mail.claim_next(db, settings)
    assert mail.mark_sending(db, claim)
    expire(db)
    assert not mail.finish(db, settings, claim, "SENDING", "ACCEPTED")
    mail.recover(db, settings)
    assert notification(db).status == "UNKNOWN"
    assert mail.discover(db, settings) == 0
    assert mail.claim_next(db, settings) is None
    assert counts(db) == (1, 1, 1)


@postgres
def test_deterministic_minimal_email_template(mail_db):
    db, settings = mail_db
    lead, _ = confirm(db)
    commit_task(db, lead)
    mail.discover(db, settings)
    claim = mail.claim_next(db, settings)
    body = mail.make_message(claim)
    assert body == mail.make_message(claim)
    parsed = BytesParser(policy=policy.default).parsebytes(body)
    assert parsed["To"] == settings.recipient
    assert parsed["Message-ID"] == claim.message_id
    assert "A follow-up task is available" in parsed.get_content()
    assert lead in parsed.get_content() and "P001" in parsed.get_content()
    for private in ("Synthetic secret name", "Synthetic private message", "0000000000"):
        assert private not in parsed.get_content()


@postgres
def test_expired_submit_does_not_call_smtp_data(mail_db, monkeypatch):
    db, settings = mail_db
    lead, _ = confirm(db)
    commit_task(db, lead)
    mail.discover(db, settings)
    claim = mail.claim_next(db, settings)

    class FakeSMTP:
        def __init__(self, *_args): pass
        def connect(self, *_args): return 220, b"hello"
        def ehlo(self): return 250, b"hello"
        def mail(self, _sender): return 250, b"sender"
        def rcpt(self, _recipient):
            expire(db)  # Lease expires after the SMTP envelope was prepared.
            return 250, b"recipient"
        def data(self, _body): pytest.fail("An expired claim submitted DATA")
        def close(self): pass

    monkeypatch.setattr(mail, "DeadlineSMTP", FakeSMTP)
    mail.deliver(db, settings, claim)
    assert notification(db).accepted_at is None
    assert notification(db).status == "CLAIMED"


@postgres
@pytest.mark.parametrize(
    ("result", "expected"), [(451, "RETRY"), (550, "FAILED"), (None, "UNKNOWN")],
)
def test_smtp_outcome_after_persisted_sending(mail_db, monkeypatch, result, expected):
    db, settings = mail_db
    lead, _ = confirm(db)
    commit_task(db, lead)
    mail.discover(db, settings)
    claim = mail.claim_next(db, settings)

    class FakeSMTP:
        def __init__(self, *_args): pass
        def connect(self, *_args): return 220, b"hello"
        def ehlo(self): return 250, b"hello"
        def mail(self, _sender): return 250, b"sender"
        def rcpt(self, _recipient): return 250, b"recipient"

        def data(self, _body):
            assert notification(db).status == "SENDING"
            if result is None:
                raise mail.smtplib.SMTPServerDisconnected("Synthetic lost final reply")
            return result, b"synthetic response"

        def close(self): pass

    monkeypatch.setattr(mail, "DeadlineSMTP", FakeSMTP)
    mail.deliver(db, settings, claim)
    actual = notification(db)
    assert actual.status == expected and actual.accepted_at is None
    commit_task(db, lead)
    assert counts(db) == (1, 1, 1)
    with db.connect() as conn:
        assert conn.scalar(text("SELECT count(*) FROM follow_up_tasks")) == 1
        assert conn.scalar(text("SELECT delivery_status FROM outbox_events")) == "PENDING"
    assert (actual.next_attempt_at is not None) == (expected == "RETRY")
    assert mail.claim_next(db, settings) is None
