"""Send independent staff notifications to the local Mailpit sandbox or an expressly enabled Gmail test inbox."""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.policy import SMTP
from email.utils import format_datetime
import logging
import os
from pathlib import Path
import re
import smtplib
import ssl
from time import monotonic, sleep
from uuid import UUID, uuid4

from sqlalchemy import and_, case, create_engine, exists, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from backend.database.email_notifications import EmailNotification as Notification
from backend.database.lead_models import LeadRecord  # Registers the outbox foreign-key target.
from backend.database.lead_operations_models import FollowUpTaskRecord as Task, OutboxEventRecord as Event

logger = logging.getLogger(__name__)
TYPE = "STAFF_ENQUIRY"
TEMPLATE_VERSION = "2"
GMAIL_TEMPLATE_VERSION = "gmail-test-1"
GMAIL_TEST_DATABASE = "property_agent_gmail_test"
BATCH_SIZE = 25
SANDBOX_MAILBOX = re.compile(r"[a-z0-9][a-z0-9_+-]*(?:\.[a-z0-9_+-]+)*@example\.test", re.ASCII)
GMAIL_MAILBOX = re.compile(r"[a-z0-9][a-z0-9_+-]*(?:\.[a-z0-9_+-]+)*@gmail\.com", re.ASCII)
PROPERTY_REFERENCE = re.compile(r"[A-Za-z0-9_-]{1,20}", re.ASCII)


def allowed_mailbox(address):
    return len(address.partition("@")[0]) <= 64 and SANDBOX_MAILBOX.fullmatch(address) is not None


def gmail_mailbox(address):
    return len(address.partition("@")[0]) <= 64 and GMAIL_MAILBOX.fullmatch(address) is not None


@dataclass(frozen=True)
class GmailTest:
    event_id: str
    app_password: str = field(repr=False)

    @classmethod
    def from_env(cls, sender, recipient):
        if os.getenv("EMAIL_GMAIL_LIVE_TEST") != "1":
            raise ValueError("Gmail test requires explicit activation")
        allowlist = {address.strip() for address in os.getenv("EMAIL_GMAIL_TEST_ALLOWLIST", "").split(",")}
        if not gmail_mailbox(sender) or not all(gmail_mailbox(address) for address in allowlist):
            raise ValueError("Configure dedicated Gmail test mailboxes")
        if recipient not in allowlist:
            raise ValueError("Recipient is outside the Gmail test allowlist")
        try:
            event_id = os.environ["EMAIL_GMAIL_TEST_EVENT_ID"]
            if str(UUID(event_id)) != event_id:
                raise ValueError
            path = Path(os.environ["EMAIL_GMAIL_APP_PASSWORD_FILE"])
            password = path.read_text(encoding="ascii").strip().replace(" ", "")
        except (OSError, KeyError, ValueError):
            raise ValueError("Configure the Gmail test event and app password file") from None
        if not re.fullmatch(r"[A-Za-z0-9]{16}", password):
            raise ValueError("Invalid Gmail app password format")
        return cls(event_id, password)


@dataclass(frozen=True)
class Settings:
    activation: datetime
    sender: str
    recipient: str
    host: str = "mailpit"
    port: int = 1025
    max_attempts: int = 3
    lease_seconds: int = 30
    smtp_timeout: int = 5
    poll_interval: float = 2
    gmail: GmailTest | None = None

    @property
    def template_version(self):
        return GMAIL_TEMPLATE_VERSION if self.gmail else TEMPLATE_VERSION

    def notification_scope(self):
        scope = [Notification.template_version == self.template_version]
        if self.gmail:
            scope.extend((Notification.event_id == self.gmail.event_id,
                          Notification.sender == self.sender, Notification.recipient == self.recipient))
        return scope

    @classmethod
    def from_env(cls):
        if os.getenv("EMAIL_NOTIFICATIONS_ENABLED", "0") == "0":
            return None
        if os.getenv("EMAIL_NOTIFICATIONS_ENABLED") != "1":
            raise ValueError("Invalid email enable flag")
        try:
            cutoff = os.environ["EMAIL_ACTIVATION_UTC"]
            activation = datetime.strptime(cutoff, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
            if activation.strftime("%Y-%m-%dT%H:%M:%SZ") != cutoff:
                raise ValueError
            sender = os.environ["EMAIL_SENDER"]
            recipient = os.environ["EMAIL_RECIPIENT"]
        except (KeyError, ValueError):
            raise ValueError("Configure a fixed UTC email cutoff, sender and recipient") from None
        mode = os.getenv("EMAIL_SMTP_MODE", "mailpit")
        if mode == "gmail-test":
            return cls(activation, sender, recipient, host="smtp.gmail.com", port=587,
                       gmail=GmailTest.from_env(sender, recipient))
        if mode != "mailpit" or not all(allowed_mailbox(address) for address in (sender, recipient)):
            raise ValueError("Mailpit requires single synthetic mailboxes under example.test")
        return cls(activation, sender, recipient)


@dataclass(frozen=True)
class Claim:
    notification_id: str
    event_id: str
    lead_id: str
    property_id: str
    sender: str
    recipient: str
    template_version: str
    message_id: str
    created_at: datetime
    token: str
    attempts: int
    deadline: float


def follow_up_exists(event_id, lead_id, property_id):
    return select(literal(1)).where(
        Task.event_id == event_id, Task.lead_id == lead_id,
        Task.property_id == property_id, Task.task_type == "FOLLOW_UP",
    ).exists()


def discover(engine, settings):
    property_id = Event.payload["property_id"].as_string()
    source = (
        select(
            func.cast(func.gen_random_uuid(), Notification.notification_id.type),
            Event.event_id, literal(TYPE), Event.aggregate_id,
            case((func.length(property_id).between(1, 20), property_id), else_=""),
            literal(settings.sender), literal(settings.recipient), literal(settings.template_version),
            literal("<lead-confirmed.") + Event.event_id + literal("@example.test>"),
        )
        .where(
            Event.event_type == "LeadCreated", Event.created_at >= settings.activation,
            follow_up_exists(Event.event_id, Event.aggregate_id, property_id),
            ~exists().where(Notification.event_id == Event.event_id, Notification.notification_type == TYPE),
        )
        .order_by(Event.created_at, Event.event_id)
        .limit(BATCH_SIZE)
    )
    if settings.gmail:
        source = source.where(Event.event_id == settings.gmail.event_id)
    # Concurrent discovery can hit either the event/type key or the stable Message-ID key.
    statement = insert(Notification).from_select(
        ["notification_id", "event_id", "notification_type", "lead_id", "property_id",
         "sender", "recipient", "template_version", "message_id"], source,
    ).on_conflict_do_nothing().returning(Notification.notification_id)
    with Session(engine) as session, session.begin():
        return len(session.scalars(statement).all())


def available(now):
    return or_(
        Notification.status == "PENDING",
        and_(Notification.status == "RETRY", Notification.next_attempt_at <= now),
        and_(Notification.status == "CLAIMED", Notification.lease_expires_at <= now),
    )


def recover(engine, settings):
    with Session(engine) as session, session.begin():
        now = func.clock_timestamp()
        exhausted = and_(available(now), Notification.attempts >= settings.max_attempts)
        ambiguous = and_(Notification.status == "SENDING", Notification.lease_expires_at <= now)
        abandoned = session.scalars(
            select(Notification).where(*settings.notification_scope(), or_(exhausted, ambiguous))
            .order_by(Notification.created_at, Notification.notification_id)
            .limit(BATCH_SIZE).with_for_update(skip_locked=True)
        )
        for row in abandoned:
            is_ambiguous = row.status == "SENDING"
            row.status = "UNKNOWN" if is_ambiguous else "FAILED"
            row.last_error = "SUBMISSION_LEASE_EXPIRED" if is_ambiguous else "ATTEMPT_LIMIT_REACHED"
            row.claim_token = row.lease_expires_at = row.next_attempt_at = None


def claim_next(engine, settings):
    # Start the local clock before the DB clock so the SMTP deadline is conservative.
    deadline = monotonic() + settings.lease_seconds
    with Session(engine) as session, session.begin():
        row = session.scalar(
            select(Notification).where(
                *settings.notification_scope(),
                available(func.clock_timestamp()), Notification.attempts < settings.max_attempts,
                follow_up_exists(Notification.event_id, Notification.lead_id, Notification.property_id),
                select(literal(1)).where(
                    Event.event_id == Notification.event_id,
                    Event.created_at >= settings.activation,
                    Event.event_type == "LeadCreated",
                ).exists(),
            )
            .order_by(func.coalesce(Notification.next_attempt_at, Notification.lease_expires_at,
                                    Notification.created_at), Notification.notification_id)
            .limit(1).with_for_update(skip_locked=True)
        )
        if row is None:
            return None
        leased_at = session.scalar(select(func.clock_timestamp()))
        row.status = "CLAIMED"
        row.attempts += 1
        row.claim_token = str(uuid4())
        row.lease_expires_at = leased_at + timedelta(seconds=settings.lease_seconds)
        row.next_attempt_at = None
        return Claim(row.notification_id, row.event_id, row.lead_id, row.property_id, row.sender, row.recipient,
                     row.template_version, row.message_id, row.created_at, row.claim_token, row.attempts, deadline)


def active_claim(claim, status):
    return (
        Notification.notification_id == claim.notification_id, Notification.claim_token == claim.token,
        Notification.status == status, Notification.lease_expires_at > func.clock_timestamp(),
    )


def mark_sending(engine, claim):
    if monotonic() >= claim.deadline:
        return False
    statement = (
        update(Notification)
        .where(*active_claim(claim, "CLAIMED"),
               follow_up_exists(claim.event_id, claim.lead_id, claim.property_id))
        .values(status="SENDING")
        .returning(Notification.notification_id)
    )
    with Session(engine) as session, session.begin():
        return session.scalar(statement) is not None


def finish(engine, settings, claim, phase, outcome, code=None):
    now = func.clock_timestamp()
    delay = None
    if outcome == "RETRY":
        if claim.attempts >= settings.max_attempts:
            outcome = "FAILED"
        else:
            delay = timedelta(seconds=min(300, 5 * 2 ** min(claim.attempts - 1, 6)))
    with Session(engine) as session, session.begin():
        return session.scalar(
            update(Notification).where(*active_claim(claim, phase))
            .values(
                status=outcome, last_error=code, claim_token=None, lease_expires_at=None,
                accepted_at=now if outcome == "ACCEPTED" else None,
                next_attempt_at=now + delay if delay else None,
            ).returning(Notification.notification_id)
        ) is not None


def make_message(claim, settings=None):
    gmail = settings.gmail if settings else None
    if gmail:
        addresses_valid = (claim.event_id == gmail.event_id and claim.sender == settings.sender
                           and claim.recipient == settings.recipient
                           and all(gmail_mailbox(address) for address in (claim.sender, claim.recipient)))
    else:
        addresses_valid = all(allowed_mailbox(address) for address in (claim.sender, claim.recipient))
    version = GMAIL_TEMPLATE_VERSION if gmail else TEMPLATE_VERSION
    if not addresses_valid or claim.template_version != version or not PROPERTY_REFERENCE.fullmatch(claim.property_id):
        raise ValueError("Invalid staff notification template data")
    lead_id = str(UUID(claim.lead_id))
    event_id = str(UUID(claim.event_id))
    if claim.message_id != f"<lead-confirmed.{event_id}@example.test>":
        raise ValueError("Invalid stored Message-ID")
    message = EmailMessage(policy=SMTP)
    message["From"] = claim.sender
    message["To"] = claim.recipient
    message["Date"] = format_datetime(claim.created_at.astimezone(timezone.utc))
    label = "[AI Property Agent test] " if gmail else ""
    message["Subject"] = label + "Follow-up task ready for a confirmed property enquiry"
    message["Message-ID"] = claim.message_id
    message.set_content(
        ("Synthetic AI Property Agent test notification.\n\n" if gmail else "")
        + f"A follow-up task is available for a confirmed property enquiry.\n\nLead: {lead_id}\n"
        f"Property: {claim.property_id}\n\nOpen the staff dashboard to review the follow-up task.\n"
    )
    return message.as_bytes()


class MalformedSMTPReply(smtplib.SMTPException):
    """Invalid wire response, distinct from a server's explicit SMTP rejection."""


class DeadlineSMTP(smtplib.SMTP):
    def __init__(self, deadline, timeout):
        self.deadline = deadline
        self.operation_timeout = timeout
        super().__init__(timeout=self.remaining())

    def connect(self, host, port):
        # smtplib uses _host for certificate hostname verification during STARTTLS.
        self._host = host
        return super().connect(host, port)

    def remaining(self):
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        return min(remaining, self.operation_timeout)

    def send(self, data):
        # smtplib's DATA path calls send again for the message bytes.
        if self.sock is not None:
            self.sock.settimeout(self.remaining())
        return super().send(data)

    def getreply(self):
        # smtplib accepts a numeric prefix on malformed lines and can synthesize
        # a 500 for an oversized line. Neither is a trustworthy final DATA reply.
        if self.file is None:
            self.file = self.sock.makefile("rb")
        code = None
        lines = []
        for _ in range(50):
            self.sock.settimeout(self.remaining())
            line = self.file.readline(8193)
            if not line:
                raise smtplib.SMTPServerDisconnected("SMTP closed before a complete reply")
            match = re.fullmatch(rb"([2-5][0-9]{2})(?:([ -])([^\r\n]*))?\r\n", line)
            if len(line) > 8192 or match is None:
                raise MalformedSMTPReply
            current = int(match[1])
            if code is not None and current != code:
                raise MalformedSMTPReply
            code = current
            lines.append(match[3] or b"")
            if match[2] != b"-":
                return code, b"\n".join(lines)
        raise MalformedSMTPReply


def require_code(reply, expected):
    code, response = reply
    if code != expected:
        raise smtplib.SMTPResponseException(code, response)


class SMTPSetupError(Exception):
    def __init__(self, code, retryable=False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def authenticate_gmail(smtp, settings):
    try:
        context = ssl.create_default_context()
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        require_code(smtp.starttls(context=context), 220)
        if not isinstance(smtp.sock, ssl.SSLSocket):
            raise SMTPSetupError("SMTP_TLS_ERROR")
        require_code(smtp.ehlo(), 250)
    except (smtplib.SMTPException, OSError, ValueError):
        raise SMTPSetupError("SMTP_TLS_ERROR") from None
    try:
        require_code(smtp.login(settings.sender, settings.gmail.app_password), 235)
    except smtplib.SMTPResponseException as error:
        raise SMTPSetupError("SMTP_AUTH_ERROR", 400 <= error.smtp_code < 500) from None
    except (smtplib.SMTPException, OSError, ValueError):
        raise SMTPSetupError("SMTP_AUTH_ERROR") from None


def deliver(engine, settings, claim):
    phase = "CLAIMED"
    smtp = None
    try:
        body = make_message(claim, settings)
        smtp = DeadlineSMTP(claim.deadline, settings.smtp_timeout)
        require_code(smtp.connect(settings.host, settings.port), 220)
        require_code(smtp.ehlo(), 250)
        if settings.gmail:
            authenticate_gmail(smtp, settings)
        require_code(smtp.mail(claim.sender), 250)
        require_code(smtp.rcpt(claim.recipient), 250)
        if not mark_sending(engine, claim):
            return
        phase = "SENDING"
        require_code(smtp.data(body), 250)
        outcome, code = "ACCEPTED", None
    except SMTPSetupError as error:
        outcome, code = ("RETRY" if error.retryable else "FAILED"), error.code
    except ValueError:
        outcome = "UNKNOWN" if phase == "SENDING" else "FAILED"
        code = "SMTP_OUTCOME_UNKNOWN" if phase == "SENDING" else "INVALID_NOTIFICATION"
    except MalformedSMTPReply:
        outcome = "UNKNOWN" if phase == "SENDING" else "FAILED"
        code = "SMTP_INVALID_REPLY"
    except smtplib.SMTPResponseException as error:
        if 400 <= error.smtp_code < 500:
            outcome, code = "RETRY", "SMTP_TEMPORARY_REJECTION"
        elif 500 <= error.smtp_code < 600:
            outcome, code = "FAILED", "SMTP_PERMANENT_REJECTION"
        else:
            outcome = "UNKNOWN" if phase == "SENDING" else "FAILED"
            code = "SMTP_UNEXPECTED_REPLY"
    except (smtplib.SMTPException, OSError):
        outcome = "UNKNOWN" if phase == "SENDING" else "RETRY"
        code = "SMTP_OUTCOME_UNKNOWN" if phase == "SENDING" else "SMTP_CONNECTION_ERROR"
    finally:
        if smtp is not None:
            smtp.close()
    if finish(engine, settings, claim, phase, outcome, code):
        logger.info("Email notification %s: %s", claim.notification_id, outcome)


def run_once(engine, settings):
    discover(engine, settings)
    recover(engine, settings)
    claim = claim_next(engine, settings)
    if claim is not None:
        deliver(engine, settings, claim)
    return claim is not None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--once", action="store_true", help="Discover a batch and process at most one notification")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        settings = Settings.from_env()
        if settings is None:
            logger.info("Staff email automation is disabled")
            return 0
        url = make_url(os.getenv("EMAIL_DATABASE_URL", ""))
        if (url.drivername != "postgresql+psycopg" or url.username != "property_email_worker"
                or not url.host or not url.database):
            raise ValueError("Configure a dedicated PostgreSQL email worker connection")
        if settings.gmail and (not args.once or url.database != GMAIL_TEST_DATABASE):
            raise ValueError("Gmail requires the dedicated test database and --once")
        engine = create_engine(url, pool_pre_ping=True)
    except (ValueError, SQLAlchemyError):
        logger.error("Invalid email worker configuration")
        return 1
    try:
        while True:
            try:
                processed = run_once(engine, settings)
            except SQLAlchemyError:
                logger.error("Email notification database operation failed")
                if args.once:
                    return 1
                processed = False
            if args.once:
                return 0
            if not processed:
                sleep(settings.poll_interval)
    except KeyboardInterrupt:
        return 0
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
