from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.database.admin_models import AdminAccount
from backend.database.email_notifications import EmailNotification
from backend.database.lead_models import LeadRecord
from backend.database.lead_operations_models import FollowUpTaskRecord, OutboxEventRecord
from backend.main import app
from backend.routers.admin import admin_engine
from backend.services.admin_ingestion import hash_password

pytestmark = pytest.mark.skipif(os.getenv("RUN_POSTGRES_TESTS") != "1", reason="requires isolated PostgreSQL")
PASSWORD = "synthetic email monitoring password"
ROOT = "/staff/email-notifications"


def seed_email_monitoring(engine):
    now = datetime.now(timezone.utc)
    events = {}
    with Session(engine) as session, session.begin():
        for role in ("staff", "admin", "disabled"):
            session.add(AdminAccount(username=f"email-{role}", role=role, password_hash=hash_password(PASSWORD)))
        for i, state in enumerate(("ACCEPTED", "ACCEPTED", "PENDING", "CLAIMED", "SENDING",
                                   "RETRY", "FAILED", "UNKNOWN", "MISSING", "MISMATCH")):
            lead, event, task = (str(uuid4()) for _ in range(3))
            created = now - timedelta(minutes=i + 1)
            session.add(LeadRecord(lead_id=lead, property_id="P001", customer_name="private-demo-name",
                                   phone="0000000000", message="private-demo-message",
                                   contact_purpose="Synthetic", consented_at=created))
            session.flush()
            session.add(OutboxEventRecord(event_id=event, event_type="LeadCreated", aggregate_id=lead,
                                         payload={}, delivery_status="PENDING"))
            session.flush()
            session.add(FollowUpTaskRecord(task_id=task, event_id=event,
                                            lead_id=events["ACCEPTED"][0] if state == "MISMATCH" else lead,
                                            property_id="P001", status="COMPLETED" if state == "UNKNOWN" else "PENDING"))
            events[state] = (lead, event, task)
            if state == "MISSING":
                continue
            processing = state in ("CLAIMED", "SENDING")
            status = "PENDING" if state == "MISMATCH" else state
            session.add(EmailNotification(notification_id=str(uuid4()), event_id=event, notification_type="STAFF_ENQUIRY",
                                          lead_id=lead, property_id="P001", sender="private-sender@example.test",
                                          recipient="private-recipient@example.test", template_version="2",
                                          message_id=(f"<lead-confirmed.{event}@example.test>"
                                                      if state != "MISMATCH" else "private-address@example.test"),
                                          status=status, attempts=0 if status == "PENDING" else 2,
                                          created_at=created,
                                          accepted_at=created + timedelta(seconds=(i + 1) * 10)
                                          if state == "ACCEPTED" else None,
                                          next_attempt_at=now + timedelta(minutes=1) if state == "RETRY" else None,
                                          lease_expires_at=now + timedelta(minutes=1) if processing else None,
                                          claim_token="private-claim-token" if processing else None,
                                          last_error={"FAILED": "private raw driver text",
                                                      "UNKNOWN": "SMTP_OUTCOME_UNKNOWN",
                                                      "RETRY": "SMTP_TEMPORARY_REJECTION"}.get(state)))
    return events


def test_email_monitoring_metrics_access_associations_and_sanitization(database, monkeypatch):
    app.dependency_overrides[admin_engine] = lambda: database
    try:
        with TestClient(app) as client:
            for path in (ROOT, ROOT + "/overview", "/staff/events/no-such-event/email-notification"):
                assert client.get(path).status_code == 401
            cases = seed_email_monitoring(database)

            def token(role):
                response = client.post("/staff/login", json={"username": f"email-{role}", "password": PASSWORD})
                return response

            assert token("disabled").status_code in (401, 403)
            staff, admin = [{"Authorization": f"Bearer {token(role).json()['access_token']}"}
                            for role in ("staff", "admin")]
            response = client.get(ROOT + "/overview", headers=staff)
            assert response.headers["cache-control"] == "no-store"
            metrics = response.json()
            assert metrics == client.get(ROOT + "/overview", headers=admin).json()
            assert metrics["total"] == 9
            assert metrics["status_counts"] == {
                "ACCEPTED": 2, "PENDING": 2, "CLAIMED": 1, "SENDING": 1, "RETRY": 1, "FAILED": 1, "UNKNOWN": 1,
            }
            assert metrics["smtp_acceptance_rate"] == pytest.approx(2 / 3)
            assert metrics["average_notification_latency_seconds"] == 15.0
            pending = [client.get(f"{ROOT}?status=PENDING&limit=1&offset={n}", headers=staff).json()
                       for n in range(3)]
            assert pending[0][0]["notification_id"] != pending[1][0]["notification_id"]
            assert pending[2] == []
            assert client.get(ROOT + "?limit=101", headers=staff).status_code == 422
            assert client.get(ROOT + "?status=DELIVERED", headers=staff).status_code == 422
            for status in ("RETRY", "FAILED", "UNKNOWN"):
                row, = client.get(ROOT, params={"status": status}, headers=admin).json()
                lead, event, task = cases[status]
                assert (row["status"], row["lead_id"], row["event_id"], row["task_id"]) == (status, lead, event, task)
                assert row["message_id"] == f"<lead-confirmed.{event}@example.test>"
                assert (row["next_attempt_at"] is not None) == (status == "RETRY")
            assert client.get(ROOT + "?status=FAILED", headers=staff).json()[0]["error_summary"] == "Email delivery error"
            rows = client.get(ROOT, headers=staff)
            assert all(secret not in rows.text for secret in ("private", "recipient", "sender", "claim_token",
                                                             "lease_expires_at", "last_error", "customer_name", "phone"))
            mismatch = next(row for row in rows.json() if row["event_id"] == cases["MISMATCH"][1])
            assert mismatch["task_id"] is mismatch["message_id"] is None
            lead, unknown_event, task = cases["UNKNOWN"]
            assert client.get(f"/staff/tasks/{task}", headers=staff).json()["status"] == "COMPLETED"
            assert client.get(f"/staff/events/{unknown_event}", headers=staff).json()["delivery_status"] == "PENDING"
            assert client.get(f"/staff/events/{unknown_event}/email-notification", headers=staff).json()[
                "notification"]["status"] == "UNKNOWN"

            path = f"/staff/events/{cases['MISSING'][1]}/email-notification"
            for enabled in (False, True):
                monkeypatch.setenv("EMAIL_NOTIFICATIONS_ENABLED", str(int(enabled)))
                assert client.get(path, headers=staff).json() == {
                    "email_automation_enabled": enabled, "notification": None,
                }
                pending_event = cases["PENDING"][1]
                assert client.get(f"/staff/events/{pending_event}/email-notification", headers=staff).json()[
                    "notification"]["status"] == "PENDING"
            assert client.get("/staff/events/absent/email-notification", headers=staff).status_code == 404
    finally:
        app.dependency_overrides.pop(admin_engine)


def test_empty_metrics_are_null(database):
    from sqlalchemy import delete
    with Session(database) as session, session.begin():
        session.execute(delete(EmailNotification))
    from backend.routers.staff import email_overview_query
    result = email_overview_query(database)
    assert result["total"] == 0
    assert all(value == 0 for value in result["status_counts"].values())
    assert result["smtp_acceptance_rate"] is result["average_notification_latency_seconds"] is None
