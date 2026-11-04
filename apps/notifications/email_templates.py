"""Shared HTML presentation for every notification email."""

from __future__ import annotations

from urllib.parse import urljoin

from django.conf import settings
from django.template.loader import render_to_string
from django.utils.html import strip_tags

BRAND_LOGO_URL = "https://res.cloudinary.com/odpip1h9/image/upload/f_auto,q_auto/edu_logo"

ACTION_LABELS = {
    "verify_email": "Confirm email address",
    "password_reset": "Reset password",
    "payment_received": "View payment",
    "document_rejected": "Review document",
    "document_verified": "View checklist",
    "application_status": "View application",
    "checklist_nudge": "Continue checklist",
}


def absolute_action_url(action_url: str) -> str:
    if not action_url:
        return ""
    base_url = f"{settings.FRONTEND_BASE_URL.rstrip('/')}/"
    return urljoin(base_url, action_url)


def render_email_html(notification) -> str:
    body_text = " ".join(strip_tags(notification.body).split())
    return render_to_string(
        "notifications/email/base.html",
        {
            "brand_name": settings.SITE_NAME,
            "brand_logo_url": BRAND_LOGO_URL,
            "subject": notification.subject or settings.SITE_NAME,
            "body": notification.body,
            "recipient_name": notification.recipient.get_full_name(),
            "preheader": body_text[:150],
            "action_url": absolute_action_url(notification.action_url),
            "action_label": ACTION_LABELS.get(notification.template_key, "Open Nasuru"),
        },
    )


def render_email_text(notification) -> str:
    """Readable plain-text counterpart for mail clients that suppress HTML."""
    subject = notification.subject or settings.SITE_NAME
    lines = [settings.SITE_NAME.upper(), "=" * len(settings.SITE_NAME), "", subject, ""]
    recipient_name = notification.recipient.get_full_name()
    if recipient_name:
        lines.extend((f"Hello {recipient_name},", ""))
    lines.extend((notification.body.strip(), ""))

    action_url = absolute_action_url(notification.action_url)
    if action_url:
        lines.extend((f"{ACTION_LABELS.get(notification.template_key, 'Open Nasuru')}:", action_url, ""))

    lines.extend(("—", "This is an automated email from Nasuru. Please do not reply."))
    return "\n".join(lines)
