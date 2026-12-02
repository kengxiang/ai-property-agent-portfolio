from streamlit.testing.v1 import AppTest


def test_staff_sections_navigation_and_task_controls():
    app = AppTest.from_string("""
import streamlit as st
from frontend.staff import render_staff

class APIError(RuntimeError):
    status = 401

def request(method, path, payload=None, token=None, **kwargs):
    if path == "/staff/login":
        return {"access_token": "demo"}
    if token != "demo":
        raise APIError()
    current = st.session_state.get("demo_task", "PENDING")
    task = {"task_id": "task-a", "status": current}
    event = {
        "event_id": "event-a", "aggregate_id": "lead-a", "delivery_status": "FAILED",
        "attempts": 5, "property_id": "P001", "task_id": None,
        "error_summary": "Webhook returned HTTP 403. The request was rejected.",
        "last_failure_at": None, "requires_attention": True, "attention_reason": "Task missing",
    }
    lead = {"lead_id": "lead-a", "follow_up_status": "AUTOMATION_FAILED",
            "follow_up_note": "Task missing", "event_id": "event-a", "task_id": None}
    if path == "/staff/tasks/task-a" and method == "PATCH":
        st.session_state.demo_task = payload["status"]
        return task
    return {
        "/staff/logout": True,
        "/staff/overview": {"total_leads": 1, "tasks": {state: int(state == current)
                              for state in ("PENDING", "IN_PROGRESS", "COMPLETED")},
                            "delivered": 0, "failed": 1, "requires_attention": 1,
                            "overall_event_delivery_rate": 0},
        "/staff/leads": [lead], "/staff/leads/lead-a": lead,
        "/staff/events": [event], "/staff/events/event-a": event, "/staff/tasks": [task],
    }[path]

render_staff(request, APIError)
""").run()

    def click(label):
        next(button for button in app.button if button.label == label).click().run()
        assert not app.exception

    assert not app.metric
    click("Sign in")
    assert next(m.value for m in app.metric if m.label == "Overall Event Delivery Rate") == "0.0%"
    app.radio[0].set_value("Leads").run()
    assert app.dataframe[0].value["follow_up_status"].tolist() == ["Automation failed"]
    app.selectbox[0].set_value("lead-a").run()
    assert any(e.label == "Investigate related event" for e in app.expander)
    app.radio[0].set_value("Automation").run()
    assert app.dataframe[0].value["Attention"].tolist() == ["REQUIRES ATTENTION"]
    app.selectbox[0].set_value("event-a").run()
    assert any("request was rejected" in t.value for t in app.text)
    app.radio[0].set_value("Follow-up tasks").run()
    app.selectbox[0].set_value("task-a").run()
    click("Start task")
    click("Complete task")
    app.run()
    assert any("COMPLETED" in t.value for t in app.text)
    app.radio[0].set_value("Overview").run()
    assert next(m.value for m in app.metric if m.label == "Completed Tasks") == "1"
    click("Sign out")
    assert not app.metric


def test_email_filter_empty_unknown_and_api_failure():
    app = AppTest.from_string("""
import streamlit as st
from frontend.staff import render_staff
class APIError(RuntimeError):
    status = 503

def request(method, path, payload=None, token=None, **kwargs):
    if path == "/staff/login":
        return {"access_token": "test"}
    if path == "/staff/overview":
        raise APIError()
    if path.endswith("/overview"):
        if st.session_state.get("force_error"):
            raise APIError()
        values = {s: int(s == "UNKNOWN") for s in
                  ("PENDING", "CLAIMED", "SENDING", "ACCEPTED", "RETRY", "FAILED", "UNKNOWN")}
        return {"email_automation_enabled": False, "total": 1, "status_counts": values,
                "smtp_acceptance_rate": None, "average_notification_latency_seconds": None}
    if path == "/staff/email-notifications":
        if kwargs["params"].get("status") == "RETRY":
            return []
        return [{"notification_id": "n", "event_id": "e", "lead_id": "l", "task_id": "t",
                 "status": "UNKNOWN", "attempts": 1, "created_at": "2026-12-02", "accepted_at": None,
                 "next_attempt_at": None, "error_summary": "SMTP outcome uncertain", "message_id": "<trace>"}]
    raise AssertionError(path)

render_staff(request, APIError)
""").run()
    next(b for b in app.button if b.label == "Sign in").click().run()
    app.radio[0].set_value("Email Notifications").run()
    assert not app.exception
    assert any("disabled" in i.value for i in app.info)
    assert any("manual verification" in w.value for w in app.warning)
    assert next(m.value for m in app.metric if m.label == "SMTP acceptance rate") == "N/A"
    assert app.dataframe[0].value["Follow-up task ID"].tolist() == ["t"]
    app.selectbox[0].set_value("RETRY").run()
    assert any("No email notification records" in i.value for i in app.info)
    app.session_state.force_error = True
    app.run()
    assert app.error and not app.dataframe and not app.exception
