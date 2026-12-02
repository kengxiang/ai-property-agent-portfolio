from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from backend.database.models import Base


class EmailNotification(Base):
    __tablename__ = "email_notifications"

    notification_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    event_id: Mapped[str] = mapped_column(ForeignKey("outbox_events.event_id", ondelete="RESTRICT"))
    notification_type: Mapped[str] = mapped_column(String(40))
    lead_id: Mapped[str] = mapped_column(String(36))
    property_id: Mapped[str] = mapped_column(String(20))
    sender: Mapped[str] = mapped_column(String(254))
    recipient: Mapped[str] = mapped_column(String(254))
    template_version: Mapped[str] = mapped_column(String(20))
    message_id: Mapped[str] = mapped_column(String(100), unique=True)
    status: Mapped[str] = mapped_column(String(16), server_default="PENDING")
    attempts: Mapped[int] = mapped_column(Integer, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    lease_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    claim_token: Mapped[str | None] = mapped_column(String(36))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(40))

    __table_args__ = (
        UniqueConstraint("event_id", "notification_type", name="uq_email_event_type"),
        CheckConstraint("status IN ('PENDING','CLAIMED','SENDING','ACCEPTED','RETRY','FAILED','UNKNOWN')",
                        name="ck_email_status"),
        CheckConstraint("attempts >= 0", name="ck_email_attempts"),
        CheckConstraint(
            "(status IN ('CLAIMED','SENDING') AND claim_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status NOT IN ('CLAIMED','SENDING') AND claim_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_email_claim",
        ),
        CheckConstraint("(status = 'RETRY') = (next_attempt_at IS NOT NULL)", name="ck_email_retry_time"),
        CheckConstraint("(status = 'ACCEPTED') = (accepted_at IS NOT NULL)", name="ck_email_acceptance"),
        Index("ix_email_due", "status", "next_attempt_at", "created_at"),
        Index("ix_email_lease", "status", "lease_expires_at"),
    )
