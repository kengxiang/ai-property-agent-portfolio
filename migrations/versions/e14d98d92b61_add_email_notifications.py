"""Persist independent staff enquiry email notifications."""

from alembic import op
import sqlalchemy as sa

revision = "e14d98d92b61"
down_revision = "b6f5d72ac119"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "email_notifications",
        sa.Column("notification_id", sa.String(36), primary_key=True),
        sa.Column("event_id", sa.String(36),
                  sa.ForeignKey("outbox_events.event_id", ondelete="RESTRICT"), nullable=False),
        sa.Column("notification_type", sa.String(40), nullable=False),
        sa.Column("lead_id", sa.String(36), nullable=False),
        sa.Column("property_id", sa.String(20), nullable=False),
        sa.Column("sender", sa.String(254), nullable=False),
        sa.Column("recipient", sa.String(254), nullable=False),
        sa.Column("template_version", sa.String(20), nullable=False),
        sa.Column("message_id", sa.String(100), nullable=False, unique=True),
        sa.Column("status", sa.String(16), server_default="PENDING", nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True)),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True)),
        sa.Column("claim_token", sa.String(36)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("accepted_at", sa.DateTime(timezone=True)),
        sa.Column("last_error", sa.String(40)),
        sa.UniqueConstraint("event_id", "notification_type", name="uq_email_event_type"),
        sa.CheckConstraint("status IN ('PENDING','CLAIMED','SENDING','ACCEPTED','RETRY','FAILED','UNKNOWN')",
                           name="ck_email_status"),
        sa.CheckConstraint("attempts >= 0", name="ck_email_attempts"),
        sa.CheckConstraint(
            "(status IN ('CLAIMED','SENDING') AND claim_token IS NOT NULL AND lease_expires_at IS NOT NULL) "
            "OR (status NOT IN ('CLAIMED','SENDING') AND claim_token IS NULL AND lease_expires_at IS NULL)",
            name="ck_email_claim",
        ),
        sa.CheckConstraint("(status = 'RETRY') = (next_attempt_at IS NOT NULL)", name="ck_email_retry_time"),
        sa.CheckConstraint("(status = 'ACCEPTED') = (accepted_at IS NOT NULL)", name="ck_email_acceptance"),
    )
    op.create_index("ix_email_due", "email_notifications", ["status", "next_attempt_at", "created_at"])
    op.create_index("ix_email_lease", "email_notifications", ["status", "lease_expires_at"])


def downgrade():
    op.drop_table("email_notifications")
