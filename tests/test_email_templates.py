from types import SimpleNamespace

import pytest
from django.core import mail
from django.test import override_settings

from apps.notifications.email_templates import render_email_html, render_email_text
from apps.notifications.providers import send_email


def notification(*, body="Your account is ready.", action_url="/ai/dashboard"):
    recipient = SimpleNamespace(email="student@example.com", get_full_name=lambda: "Ada Student")
    return SimpleNamespace(
        recipient=recipient,
        subject="Welcome to Nasuru",
        body=body,
        action_url=action_url,
        template_key="verify_email",
    )


@override_settings(FRONTEND_BASE_URL="https://nasuru.com")
def test_email_template_uses_current_brand_tokens_and_resolves_action_link():
    html = render_email_html(notification())

    assert "Nasuru" in html
    assert "background-color:#174b7a" in html
    assert "background-color:#b18424" in html
    assert "background-color:#ffffff" in html
    assert 'src="https://res.cloudinary.com/odpip1h9/image/upload/f_auto,q_auto/edu_logo"' in html
    assert "Hello Ada Student" in html
    assert 'href="https://nasuru.com/ai/dashboard"' in html
    assert "Confirm email address" in html


@pytest.mark.parametrize(
    ("template_key", "action_label"),
    [
        ("verify_email", "Confirm email address"),
        ("password_reset", "Reset password"),
        ("payment_received", "View payment"),
        ("document_rejected", "Review document"),
        ("document_verified", "View checklist"),
        ("application_status", "View application"),
        ("checklist_nudge", "Continue checklist"),
        ("staff_message", "Open Nasuru"),
    ],
)
def test_all_notification_email_types_use_the_shared_branded_layout(template_key, action_label):
    message = notification()
    message.template_key = template_key

    html = render_email_html(message)

    assert "<!doctype html>" in html
    assert action_label in html
    assert "background-color:#174b7a" in html


def test_email_template_escapes_message_content():
    html = render_email_html(notification(body="<script>alert('no')</script>"))

    assert "<script>" not in html
    assert "&lt;script&gt;" in html


@override_settings(FRONTEND_BASE_URL="https://nasuru.com")
def test_plain_text_alternative_has_clear_action_label_and_link():
    text = render_email_text(notification())

    assert text.startswith("NASURU\n======")
    assert "Hello Ada Student," in text
    assert "Confirm email address:" in text
    assert "https://nasuru.com/ai/dashboard" in text


@override_settings(FRONTEND_BASE_URL="https://nasuru.com", ZEPTOMAIL_API_KEY="")
def test_email_sends_branded_html_and_plain_text_alternatives():
    send_email(notification())

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.body.startswith("NASURU\n======")
    assert "Confirm email address:" in message.body
    assert "https://nasuru.com/ai/dashboard" in message.body
    assert len(message.alternatives) == 1
    html, mimetype = message.alternatives[0]
    assert mimetype == "text/html"
    assert "Confirm email address" in html


@override_settings(
    FRONTEND_BASE_URL="https://nasuru.com",
    ZEPTOMAIL_API_KEY="test-key",
    ZEPTOMAIL_API_URL="https://mail.example.test/send",
)
def test_zeptomail_receives_branded_html_and_structured_text(monkeypatch):
    sent = {}

    class Response:
        status_code = 200

        @staticmethod
        def raise_for_status():
            return None

    def post(url, *, headers, json, timeout):
        sent.update(url=url, headers=headers, payload=json, timeout=timeout)
        return Response()

    monkeypatch.setattr("apps.notifications.providers.requests.post", post)

    send_email(notification())

    assert sent["url"] == "https://mail.example.test/send"
    assert sent["payload"]["textbody"].startswith("NASURU\n======")
    assert "Confirm email address:" in sent["payload"]["textbody"]
    assert "background-color:#174b7a" in sent["payload"]["htmlbody"]
    assert "https://nasuru.com/ai/dashboard" in sent["payload"]["htmlbody"]
