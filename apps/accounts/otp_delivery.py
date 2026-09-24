"""Getting a sign-in code to a phone (US-001).

SMS goes through the backend named by ``PHONE_OTP_SMS_BACKEND``:

* ``console`` (the default, for development): writes the code to the log;
  refused in deployed environments, where it would silently send nothing.
* ``termii``: Termii's DND route, which reaches Nigerian numbers that have
  opted out of promotional SMS — the ones a generic route drops.

WhatsApp uses the Meta Cloud API account already configured for notifications
(``ChannelConfig``), with an approved authentication template: a
business-initiated message to someone who has never written to us must be a
template, and Meta only allows codes in authentication templates.
"""

from __future__ import annotations

import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

TIMEOUT = 10


class DeliveryFailed(Exception):
    """The code could not be handed to the provider."""


def send(channel: str, phone_e164: str, code: str) -> None:
    if channel == "whatsapp":
        _whatsapp(phone_e164, code)
    else:
        _sms(phone_e164, code)


def _message(code: str) -> str:
    return f"Your Nasuru code is {code}. It expires in 10 minutes. Never share it with anyone."


def _sms(phone_e164: str, code: str) -> None:
    backend = getattr(settings, "PHONE_OTP_SMS_BACKEND", "console")
    if backend == "termii":
        _termii(phone_e164, code)
        return
    if settings.ENVIRONMENT in ("staging", "production"):
        raise DeliveryFailed("PHONE_OTP_SMS_BACKEND is 'console' in a deployed environment.")
    logger.warning("Sign-in code for %s: %s (console SMS backend, development only)", phone_e164, code)


def _termii(phone_e164: str, code: str) -> None:
    api_key = getattr(settings, "TERMII_API_KEY", "")
    if not api_key:
        raise DeliveryFailed("TERMII_API_KEY is not set.")
    try:
        response = requests.post(
            f"{settings.TERMII_BASE_URL.rstrip('/')}/api/sms/send",
            json={
                "api_key": api_key,
                "to": phone_e164.lstrip("+"),
                "from": settings.TERMII_SENDER_ID,
                "sms": _message(code),
                "type": "plain",
                "channel": "dnd",
            },
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise DeliveryFailed(f"Termii unreachable: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        raise DeliveryFailed(f"Termii refused the message: HTTP {response.status_code}")


def _whatsapp(phone_e164: str, code: str) -> None:
    from apps.notifications.models import Channel, ChannelConfig

    config = ChannelConfig.objects.filter(channel=Channel.WHATSAPP).first()
    template = getattr(settings, "WHATSAPP_OTP_TEMPLATE", "")
    if config is None or not config.is_live or not template:
        raise DeliveryFailed("WhatsApp codes need the WhatsApp channel and WHATSAPP_OTP_TEMPLATE set.")
    try:
        response = requests.post(
            f"https://graph.facebook.com/v21.0/{config.whatsapp_phone_number_id}/messages",
            headers={"Authorization": f"Bearer {config.access_token}", "Content-Type": "application/json"},
            json={
                "messaging_product": "whatsapp",
                "to": phone_e164.lstrip("+"),
                "type": "template",
                "template": {
                    "name": template,
                    "language": {"code": getattr(settings, "WHATSAPP_OTP_TEMPLATE_LANGUAGE", "en")},
                    # Authentication templates carry the code in the body and
                    # again in the copy-code button.
                    "components": [
                        {"type": "body", "parameters": [{"type": "text", "text": code}]},
                        {
                            "type": "button",
                            "sub_type": "url",
                            "index": "0",
                            "parameters": [{"type": "text", "text": code}],
                        },
                    ],
                },
            },
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise DeliveryFailed(f"WhatsApp unreachable: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        raise DeliveryFailed(f"WhatsApp refused the message: HTTP {response.status_code}")
