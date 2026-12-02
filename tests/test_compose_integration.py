"""Opt-in Compose smoke test with isolated volumes and a real published n8n workflow."""

import json
import os
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

from alembic.config import Config
from alembic.script import ScriptDirectory

import httpx
import pytest

from test_n8n_follow_up import WORKFLOW_FILE


ROOT = Path(__file__).resolve().parents[1]
SIGNATURE = "public.process_lead_follow_up(text, text, text, text)"


@pytest.fixture
def stack():
    project = f"p205-test-{uuid4().hex[:12]}"
    password = secrets.token_hex(24)
    secret = secrets.token_hex(24)
    email_password = secrets.token_hex(24)
    env = {
        **os.environ, "POSTGRES_DB": "property_test", "POSTGRES_USER": "property_test",
        "POSTGRES_PASSWORD": password, "N8N_WEBHOOK_SECRET": secret,
        "COMPOSE_API_PORT": "0", "COMPOSE_N8N_PORT": "0",
        "COMPOSE_FRONTEND_PORT": "0", "COMPOSE_OLLAMA_BASE_URL": "http://127.0.0.1:11435",
        "COMPOSE_MAILPIT_PORT": "0",
        "ADMIN_INGESTION_ENABLED": "1",
        "EMAIL_NOTIFICATIONS_ENABLED": "1",
        "EMAIL_ACTIVATION_UTC": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "EMAIL_SENDER": "agent@example.test", "EMAIL_RECIPIENT": "staff@example.test",
        "EMAIL_DATABASE_URL": f"postgresql+psycopg://property_email_worker:{email_password}@postgres/property_test",
        "OUTBOX_POLL_INTERVAL": "0.2", "COMPOSE_APP_IMAGE": os.getenv("COMPOSE_TEST_APP_IMAGE", "ai-property-portfolio-app:local"),
    }

    def run(*args, stdin=None):
        result = subprocess.run(
            ["docker", "compose", "--env-file", os.devnull, "-p", project,
             "--profile", "automation", *args],
            cwd=ROOT, env=env, input=stdin, text=True, capture_output=True, timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    try:
        def enable_email():
            psql(run, f"CREATE ROLE property_email_worker LOGIN PASSWORD '{email_password}';")
            psql(run, (ROOT / "docker/postgres/email-worker-grants.sql").read_text())

        yield run, secret, enable_email
    finally:
        run("--profile", "email", "down")
        if os.getenv("PRESERVE_TEST_VOLUMES") != "1":
            for volume in ("postgres_data", "n8n_data"):
                subprocess.run(
                    ["docker", "volume", "rm", f"{project}_{volume}"],
                    capture_output=True, timeout=15,
                )


def psql(run, sql):
    return run("exec", "-T", "postgres", "sh", "-c",
               'psql -XAt -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"', stdin=sql)


def published_url(run, service, port):
    return "http://" + run("port", service, str(port))


def wait_for(check):
    deadline = monotonic() + 40
    while monotonic() < deadline:
        try:
            if check():
                return
        except httpx.RequestError:
            pass
        sleep(0.4)
    pytest.fail("Compose service or automation did not become ready")


def seed_property(run):
    run("exec", "-T", "backend", "python", "-", stdin="""
from sqlalchemy.orm import Session
from backend.database.connection import get_engine
from backend.database.models import PropertyRecord
from backend.services.property_service import PropertyRepository
property_record = PropertyRepository().get_by_id("P001")
with Session(get_engine()) as session, session.begin():
    session.add(PropertyRecord(**property_record.model_dump(mode="json")))
""")

def configure_n8n(run, secret, password):
    workflow = json.loads(WORKFLOW_FILE.read_text())
    workflow["id"] = "P205LeadFollowUp"
    credentials = [
        {"id": "P205Header", "name": "Compose Test Header", "type": "httpHeaderAuth",
         "data": {"name": "X-Webhook-Secret", "value": secret}},
        {"id": "P205Postgres", "name": "Compose Test DB", "type": "postgres",
         "data": {"host": "property-db", "port": 5432, "database": "property_test",
                  "user": "follow_up_test", "password": password, "ssl": "disable"}},
    ]
    for node_name, credential in zip(("LeadCreated Webhook", "Persist or Verify Follow-up"), credentials):
        node = next(node for node in workflow["nodes"] if node["name"] == node_name)
        node["credentials"] = {credential["type"]: {"id": credential["id"], "name": credential["name"]}}
    run("stop", "n8n")
    run("run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "n8n", "-c",
        "umask 077; cat >/tmp/credentials.json; n8n import:credentials --input=/tmp/credentials.json",
        stdin=json.dumps(credentials))
    run("run", "--rm", "--no-deps", "-T", "--entrypoint", "sh", "n8n", "-c",
        "umask 077; cat >/tmp/workflow.json; n8n import:workflow --input=/tmp/workflow.json "
        "&& n8n publish:workflow --id=P205LeadFollowUp",
        stdin=json.dumps(workflow))


@pytest.mark.skipif(os.getenv("RUN_COMPOSE_TESTS") != "1", reason="requires Docker Compose and the built application image")
def test_compose_automation_survives_container_recreation(stack):
    run, secret, _enable_email = stack
    run("config", "--quiet")
    run("up", "-d", "--wait", "--wait-timeout", "75", "backend", "n8n")
    assert psql(run, "SELECT extversion FROM pg_extension WHERE extname = 'vector'") == "0.8.7"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    assert psql(run, "SELECT version_num FROM alembic_version") == ScriptDirectory.from_config(config).get_current_head()
    password = secrets.token_hex(24)
    psql(run, f"CREATE ROLE follow_up_test LOGIN PASSWORD '{password}'; "
              f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO follow_up_test;")
    seed_property(run)
    configure_n8n(run, secret, password)
    run("up", "-d", "--wait", "--wait-timeout", "75", "n8n")
    headers = {"X-Webhook-Secret": secret}
    snapshot_query = """
        SELECT e.event_id, e.aggregate_id, e.delivery_status, e.attempts, t.task_id
        FROM outbox_events e JOIN follow_up_tasks t USING (event_id)
    """
    with httpx.Client(trust_env=False, timeout=5) as client:
        api_url = published_url(run, "backend", 8000)
        n8n_url = published_url(run, "n8n", 5678)
        webhook = f"{n8n_url}/webhook/lead-created"
        assert client.get(f"{api_url}/health").status_code == 200
        assert client.get(f"{api_url}/properties/P001").status_code == 200
        assert client.get(f"{n8n_url}/healthz/readiness").status_code == 200
        wait_for(lambda: client.post(webhook, json={}).status_code in (401, 403))

        response = client.post(f"{api_url}/leads/confirm", json={
            "property_id": "P001", "customer_name": "Compose Demo", "phone": "+60123456789",
            "consent": True, "idempotency_key": str(uuid4()),
        })
        assert response.status_code == 200
        lead_id = response.json()["lead_id"]
        assert psql(run, "SELECT delivery_status FROM outbox_events") == "PENDING"
        run("up", "-d", "--wait", "--wait-timeout", "75", "worker")
        wait_for(lambda: psql(run, "SELECT delivery_status FROM outbox_events") == "DELIVERED")
        snapshot = psql(run, snapshot_query)
        event_id, task_lead, status, attempts, task_id = snapshot.split("|")
        assert (task_lead, status, attempts) == (lead_id, "DELIVERED", "1")
        assert task_id

        run("down")
        run("up", "-d", "--wait", "--wait-timeout", "75")
        new_webhook = f"{published_url(run, 'n8n', 5678)}/webhook/lead-created"
        wait_for(lambda: client.post(new_webhook, json={}).status_code in (401, 403))
        assert client.get(f"{published_url(run, 'backend', 8000)}/health").status_code == 200
        assert psql(run, "SELECT count(*) FROM leads") == "1"
        replay = client.post(new_webhook, headers=headers, json={
            "event_id": event_id, "event_type": "LeadCreated", "lead_id": lead_id, "property_id": "P001",
        })
        assert replay.status_code == 200
        assert replay.json() == {"event_id": event_id, "accepted": True}
        assert psql(run, snapshot_query) == snapshot


@pytest.mark.skipif(os.getenv("RUN_COMPOSE_TESTS") != "1", reason="requires Docker Compose and the built application image")
def test_compose_frontend_uses_internal_backend(stack):
    run, _, _enable_email = stack
    run("up", "-d", "--wait", "--wait-timeout", "75", "frontend")
    frontend_url = published_url(run, "frontend", 8501)
    assert frontend_url.startswith("http://127.0.0.1:")
    with httpx.Client(trust_env=False, timeout=5) as client:
        assert client.get(f"{frontend_url}/").status_code == 200
        assert client.get(f"{frontend_url}/_stcore/health").status_code == 200

    run("exec", "-T", "backend", "python", "-", stdin="""
from sqlalchemy.orm import Session
from backend.database.connection import get_engine
from backend.database.models import DocumentChunkRecord, DocumentRecord, PropertyRecord
from backend.services.property_service import PropertyRepository

repo = PropertyRepository()
with Session(get_engine()) as session, session.begin():
    for property_id in ("P001", "P002"):
        session.add(PropertyRecord(**repo.get_by_id(property_id).model_dump(mode="json")))
    session.flush()
    session.add(DocumentRecord(document_id="compose-demo", property_id="P001",
                              filename="demo_rules.pdf", page_count=1, content_hash="0" * 64))
    session.flush()
    session.add(DocumentChunkRecord(
        chunk_id="compose-demo-1", document_id="compose-demo", page_num=1, chunk_number=1,
        content="Cats are allowed.", embedding_model="bge-m3", embedding=[1.0] + [0.0] * 1023,
    ))
""")
    # Stub only the model server. Chat, tools, retrieval and API calls run in the real containers.
    run("exec", "-T", "-d", "backend", "python", "-c", """
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class OllamaStub(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/api/embed":
            result = {"embeddings": [[1.0] + [0.0] * 1023 for _ in request["input"]]}
        else:
            assert self.path == "/api/chat"
            messages = request["messages"]
            questions = [message["content"] for message in messages if message["role"] == "user"]
            question = questions[-1]
            is_rag = "cats" in question
            tool = next((message for message in messages if message["role"] == "tool"), None)
            reply = {"role": "assistant", "content": ""}
            if tool:
                if is_rag:
                    assert "Cats are allowed." in tool["content"]
                    reply["content"] = "Cats are allowed at P001 (demo_rules.pdf, page 1)."
                else:
                    assert "P001" in tool["content"] and "P002" not in tool["content"]
                    reply["content"] = "P001 matches your filters."
            elif question == "continue":
                reply["content"] = (
                    "More about P001." if any("P001" in earlier for earlier in questions[:-1])
                    else "Which property do you mean?"
                )
            else:
                name, args = (
                    ("search_documents", {"query": "Are cats allowed?", "property_id": "P001"})
                    if is_rag else
                    ("search_properties", {"location": "KUALA_LUMPUR", "max_price": 600000})
                )
                reply["tool_calls"] = [{"function": {"name": name, "arguments": args}}]
            result = {"model": request["model"], "message": reply, "done": True}
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.end_headers()
        self.wfile.write((json.dumps(result) + "\\n").encode())

ThreadingHTTPServer(("127.0.0.1", 11435), OllamaStub).serve_forever()
""")
    run("exec", "-T", "frontend", "python", "-", stdin="""
import os
from streamlit.testing.v1 import AppTest

assert os.environ["PROPERTY_API_BASE_URL"] == "http://backend:8000"
app = AppTest.from_file("/app/frontend/app.py", default_timeout=15).run()

def click(label):
    next(widget for widget in app.button if widget.label == label).click().run()
    assert not app.exception

assert not app.exception
assert "Property Enquiry" in [header.value for header in app.header]
options = app.selectbox(key="lead_property").options
assert any(option.startswith("P001") for option in options)
assert any(option.startswith("P002") for option in options)

click("Check Backend Connection")
assert any("connected successfully" in item.value for item in app.success)
app.chat_input[0].set_value("Show me KL properties under RM600000").run()
assert not app.error and not app.exception
assert app.dataframe[0].value["ID"].tolist() == ["P001"]
assert any("P001 matches your filters" in item.value for item in app.markdown)
app.chat_input[0].set_value("Are cats allowed at P001?").run()
assert not app.error and not app.exception
assert any("Cats are allowed at P001" in item.value for item in app.markdown)
assert any("demo_rules.pdf" in item.value and "Page 1" in item.value for item in app.markdown)
app.chat_input[0].set_value("continue").run()
assert not app.error and not app.exception
assert app.session_state.history[-1]["response"]["answer"] == "More about P001."
assert app.session_state.history[-1]["response"]["sources"] == []
another_session = AppTest.from_file("/app/frontend/app.py", default_timeout=15).run()
another_session.chat_input[0].set_value("continue").run()
assert another_session.session_state.history[-1]["response"]["answer"] == "Which property do you mean?"

click("Review Enquiry")
assert any("select a property" in item.value for item in app.error)
app.selectbox(key="lead_property").select("P001")
app.text_input(key="lead_name").set_value("Demo Alex")
app.text_input(key="lead_phone").set_value("invalid")
click("Review Enquiry")
assert any("phone number" in item.value for item in app.error)
app.text_input(key="lead_phone").set_value("+60 12-345 6789")
click("Review Enquiry")
assert app.session_state.lead_preview["draft"]["phone"] == "+60123456789"
assert next(widget for widget in app.button if widget.label == "Confirm & Submit").disabled
app.checkbox(key="lead_consent").check().run()
click("Confirm & Submit")
assert any(item.value == "Enquiry Submitted Successfully" for item in app.success)
assert any("Lead Reference ID:" in item.value for item in app.text)
""")
    assert psql(run, "SELECT property_id FROM leads") == "P001"
    assert psql(run, "SELECT delivery_status FROM outbox_events") == "PENDING"


@pytest.mark.skipif(os.getenv("RUN_COMPOSE_TESTS") != "1", reason="requires Docker Compose and Mailpit")
def test_mailpit_notification_waits_for_committed_n8n_task(stack):
    run, secret, enable_email = stack
    run("up", "-d", "--wait", "--wait-timeout", "75", "backend")
    seed_property(run)
    enable_email()
    run("--profile", "email", "up", "-d", "--wait", "email-worker")
    run("--profile", "email", "exec", "-T", "email-worker", "python", "-c",
        "import os; from automation.email_worker import Settings; settings = Settings.from_env(); "
        "assert (settings.host, settings.port, settings.gmail) == ('mailpit', 1025, None); "
        "assert os.getenv('EMAIL_GMAIL_LIVE_TEST', '0') == '0'")
    staff_password = secrets.token_hex(24)
    run("exec", "-T", "backend", "python", "-", stdin=f"""
from sqlalchemy.orm import Session
from backend.database.admin_models import AdminAccount
from backend.database.connection import get_engine
from backend.services.admin_ingestion import hash_password

with Session(get_engine()) as session, session.begin():
    session.add(AdminAccount(username="compose-email-staff", role="staff",
                             password_hash=hash_password({staff_password!r})))
""")
    api = published_url(run, "backend", 8000)
    inbox = published_url(run, "mailpit", 8025)

    def state():
        return psql(run, """
            SELECT (SELECT count(*) FROM leads),
                   (SELECT count(*) FROM outbox_events WHERE event_type = 'LeadCreated'),
                   (SELECT count(*) FROM follow_up_tasks),
                   (SELECT count(*) FROM email_notifications);
        """)

    with httpx.Client(trust_env=False, timeout=5) as client:
        wait_for(lambda: client.get(f"{inbox}/api/v1/messages").status_code == 200)
        draft = {"property_id": "P001", "customer_name": "Example Customer", "phone": "0000000000",
                 "message": "Synthetic private note"}
        assert client.post(f"{api}/leads/prepare", json=draft).is_success
        assert state() == "0|0|0|0"
        assert client.get(f"{inbox}/api/v1/messages").json()["total"] == 0
        confirmed = {**draft, "consent": True, "idempotency_key": str(uuid4())}
        first = client.post(f"{api}/leads/confirm", json=confirmed)
        assert first.status_code == 200
        assert client.post(f"{api}/leads/confirm", json=confirmed).json() == first.json()
        run("--profile", "email", "exec", "-T", "email-worker", "python", "-m", "automation.email_worker", "--once")
        assert state() == "1|1|0|0"
        assert psql(run, "SELECT delivery_status FROM outbox_events") == "PENDING"
        assert client.get(f"{inbox}/api/v1/messages").json()["total"] == 0

        run("up", "-d", "--wait", "n8n")
        password = secrets.token_hex(24)
        psql(run, f"CREATE ROLE follow_up_test LOGIN PASSWORD '{password}'; "
                  f"GRANT EXECUTE ON FUNCTION {SIGNATURE} TO follow_up_test;")
        configure_n8n(run, secret, password)
        run("up", "-d", "--wait", "n8n")
        webhook = published_url(run, "n8n", 5678) + "/webhook/lead-created"
        event_id = psql(run, "SELECT event_id FROM outbox_events")
        payload = {"event_id": event_id, "event_type": "LeadCreated",
                   "lead_id": first.json()["lead_id"], "property_id": "P001"}
        run("--profile", "email", "stop", "email-worker", "mailpit")
        for _ in range(2):
            reply = client.post(webhook, headers={"X-Webhook-Secret": secret}, json=payload)
            assert reply.status_code == 200
            assert reply.json() == {"event_id": event_id, "accepted": True}

        # Fail one real SMTP attempt with Mailpit stopped. The task and webhook ACK still exist.
        run("--profile", "email", "run", "--rm", "--no-deps", "email-worker",
            "python", "-m", "automation.email_worker", "--once")
        assert psql(run, "SELECT status, attempts FROM email_notifications") == "RETRY|1"
        assert state() == "1|1|1|1"
        reply = client.post(webhook, headers={"X-Webhook-Secret": secret}, json=payload)
        assert reply.status_code == 200 and reply.json() == {"event_id": event_id, "accepted": True}
        run("--profile", "email", "up", "-d", "--wait", "email-worker")
        inbox = published_url(run, "mailpit", 8025)
        # The webhook committed the task but the Outbox Worker has not recorded the ACK.
        wait_for(lambda: psql(run, "SELECT status FROM email_notifications") == "ACCEPTED")
        assert state() == "1|1|1|1"
        assert psql(run, "SELECT delivery_status FROM outbox_events") == "PENDING"
        messages = client.get(f"{inbox}/api/v1/messages").json()
        assert messages["total"] == 1
        item = messages["messages"][0]
        body = client.get(f'{inbox}/api/v1/message/{item["ID"]}').json()["Text"]
        assert "A follow-up task is available" in body
        assert "P001" in body and payload["lead_id"] in body
        assert all(private not in body for private in draft.values() if private != "P001")
        assert psql(run, "SELECT attempts, accepted_at IS NOT NULL FROM email_notifications") == "2|t"

        run("--profile", "email", "restart", "email-worker")
        run("--profile", "email", "exec", "-T", "email-worker", "python", "-m", "automation.email_worker", "--once")
        run("up", "-d", "--wait", "worker")
        wait_for(lambda: psql(run, "SELECT delivery_status FROM outbox_events") == "DELIVERED")
        assert state() == "1|1|1|1"
        assert client.get(f"{inbox}/api/v1/messages").json()["total"] == 1

        assert client.get(f"{api}/staff/email-notifications").status_code == 401
        login = client.post(f"{api}/staff/login", json={
            "username": "compose-email-staff", "password": staff_password,
        })
        assert login.is_success
        staff_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
        monitored = client.get(f"{api}/staff/events/{event_id}/email-notification", headers=staff_headers)
        assert monitored.is_success
        assert monitored.json()["email_automation_enabled"] is True
        row = monitored.json()["notification"]
        assert (row["status"], row["lead_id"], row["event_id"]) == ("ACCEPTED", payload["lead_id"], event_id)
        assert row["task_id"] == psql(run, "SELECT task_id FROM follow_up_tasks")
        assert {"sender", "recipient", "claim_token", "last_error", "phone"}.isdisjoint(row)
        overview = client.get(f"{api}/staff/email-notifications/overview", headers=staff_headers).json()
        assert (overview["total"], overview["smtp_acceptance_rate"]) == (1, 1.0)
