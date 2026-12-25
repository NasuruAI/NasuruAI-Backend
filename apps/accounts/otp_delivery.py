"""Getting a sign-in code to a phone (US-001).

WhatsApp is the first choice. It goes through the Zoho CPaaS account that
already sends notifications (:func:`apps.notifications.whatsapp.send_code`):
an ``otp`` Authentication template when one is approved, otherwise the general
template. The older Meta Cloud API route (``ChannelConfig`` plus
``WHATSAPP_OTP_TEMPLATE``) is still used when Zoho isn't set up.

SMS is the fallback, through the backend named by ``PHONE_OTP_SMS_BACKEND``:

* ``console`` (the default, for development): writes the code to the log;
  unavailable in deployed environments, where it would silently send nothing.
* ``termii``: Termii's DND route, which reaches Nigerian numbers that have
  opted out of promotional SMS — the ones a generic route drops.
"""

from __future__ import annotations

import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

TIMEOUT = 10


class DeliveryFailed(Exception):
    """The code could not be handed to the provider."""


def whatsapp_available() -> bool:
    from apps.notifications import whatsapp

    return whatsapp.is_configured() or _meta_whatsapp_ready()


def sms_available() -> bool:
    backend = getattr(settings, "PHONE_OTP_SMS_BACKEND", "console")
    if backend == "termii":
        return bool(getattr(settings, "TERMII_API_KEY", ""))
    return settings.ENVIRONMENT not in ("staging", "production")


def available_channels() -> list[str]:
    """The channels that can deliver a code right now, first choice first."""
    channels = []
    if whatsapp_available():
        channels.append("whatsapp")
    if sms_available():
        channels.append("sms")
    return channels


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
    from apps.notifications import whatsapp

    if whatsapp.is_configured():
        try:
            whatsapp.send_code(phone_e164, code)
        except (whatsapp.NotConfigured, whatsapp.Refused, whatsapp.Transient) as exc:
            logger.warning("WhatsApp code to %s failed: %s", whatsapp.mask(phone_e164), exc)
            raise DeliveryFailed(str(exc)) from exc
        return
    _meta_whatsapp(phone_e164, code)


def _meta_config():
    from apps.notifications.models import Channel, ChannelConfig

    config = ChannelConfig.objects.filter(channel=Channel.WHATSAPP).first()
    if config is None or not config.is_live or not getattr(settings, "WHATSAPP_OTP_TEMPLATE", ""):
        return None
    return config


def _meta_whatsapp_ready() -> bool:
    return _meta_config() is not None


def _meta_whatsapp(phone_e164: str, code: str) -> None:
    config = _meta_config()
    template = getattr(settings, "WHATSAPP_OTP_TEMPLATE", "")
    if config is None:
        raise DeliveryFailed("WhatsApp codes need Zoho, or the Meta channel and WHATSAPP_OTP_TEMPLATE.")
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
