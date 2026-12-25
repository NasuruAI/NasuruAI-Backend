"""WhatsApp through Zoho CPaaS: numbers, consent, templates and sending.

WhatsApp only lets a business start a conversation with an approved
*template*; free text is allowed only inside the 24 hours after the user last
wrote to us, which a deadline reminder never is. So every notification is sent
as a template:

* each kind of notification (``deadline``, ``document_rejected`` …) can have its
  own approved template, with the merge fields listed in :data:`TEMPLATES`;
* anything without one goes out on the ``general`` template, whose fields
  (name, title, message, link) fit every notification. Configure that one
  first and every notification reaches WhatsApp.

Template keys come from ``ZOHO_WHATSAPP_TEMPLATES`` (a JSON object of kind →
Zoho template key), so a newly approved template needs no deploy.

Zoho does not publish the response format of this endpoint, so the sender
reads it defensively: any 2xx without an error in the body is a success, 401
and 403 mean the API key is wrong, other 4xx are permanent for this message,
and 408, 429, 5xx and network errors are retried by the caller.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass

import phonenumbers
import requests
from django.conf import settings
from django.utils import timezone

logger = logging.getLogger(__name__)

TIMEOUT = 15
DEFAULT_URL = "https://cpaas.zoho.com/v1.1/whatsapp"
#: Meta's limit on a single template variable is 1024 characters; a WhatsApp
#: message is read on a phone, so stay well under it.
MAX_FIELD = 500
MAX_MESSAGE = 600


class NotConfigured(Exception):
    """Permanent: retrying will not help (no key, no template, no number, no consent)."""


class Refused(Exception):
    """Permanent: Zoho refused this message (bad number, unknown template, bad fields)."""


class Transient(Exception):
    """Worth retrying: rate limit, a Zoho outage, or the network."""


# ---------------------------------------------------------------------------
# Numbers and consent
# ---------------------------------------------------------------------------


class InvalidNumber(ValueError):
    pass


def normalise(raw: str, region: str | None = None) -> str:
    """Return ``raw`` as E.164 (``+2348012345678``) or raise :class:`InvalidNumber`.

    Numbers typed without a country code are read in ``PHONE_DEFAULT_REGION``
    (Nigeria), so ``0801 234 5678`` and ``+234 801 234 5678`` are the same.
    """
    text = (raw or "").strip()
    if not text:
        raise InvalidNumber("Enter your WhatsApp number.")
    if text.startswith("00"):
        text = "+" + text[2:]
    try:
        parsed = phonenumbers.parse(text, region or getattr(settings, "PHONE_DEFAULT_REGION", "NG"))
    except phonenumbers.NumberParseException as exc:
        raise InvalidNumber(
            "That doesn't look like a phone number. Include your country code, e.g. +234."
        ) from exc
    if not phonenumbers.is_valid_number(parsed):
        raise InvalidNumber("That number isn't valid. Check it and include your country code, e.g. +234.")
    return phonenumbers.format_number(parsed, phonenumbers.PhoneNumberFormat.E164)


def number_for(user) -> str:
    """The number we would message, as E.164, or "" if there is no usable one.

    The number chosen in notification settings wins; otherwise the verified
    sign-in number, then the contact number on the account.
    """
    profile = getattr(user, "student_profile", None)
    for raw in (
        (profile.whatsapp if profile else ""),
        getattr(user, "phone_e164", ""),
        getattr(user, "phone", ""),
    ):
        if raw:
            try:
                return normalise(raw)
            except InvalidNumber:
                continue
    return ""


def opted_in(user) -> bool:
    profile = getattr(user, "student_profile", None)
    return bool(getattr(profile, "whatsapp_opted_in_at", None))


def connect(user, raw_number: str):
    """Save the user's preferred WhatsApp number and record their consent.

    Consent is recorded with the number it was given for: changing the number
    re-records it, so we never message a number nobody agreed to.
    """
    from apps.core import audit

    profile = getattr(user, "student_profile", None)
    if profile is None:
        raise InvalidNumber("WhatsApp updates are only available on student accounts.")
    number = normalise(raw_number)
    profile.whatsapp = number
    profile.whatsapp_opted_in_at = timezone.now()
    profile.save(update_fields=["whatsapp", "whatsapp_opted_in_at", "updated_at"])
    audit.record("whatsapp_opt_in", target=user, actor=user, metadata={"number": mask(number)})
    return profile


def disconnect(user) -> None:
    from apps.core import audit

    profile = getattr(user, "student_profile", None)
    if profile is None or profile.whatsapp_opted_in_at is None:
        return
    profile.whatsapp_opted_in_at = None
    profile.save(update_fields=["whatsapp_opted_in_at", "updated_at"])
    audit.record("whatsapp_opt_out", target=user, actor=user)


def display(number: str) -> str:
    """``+2348012345678`` → ``+234 801 234 5678``."""
    try:
        return phonenumbers.format_number(
            phonenumbers.parse(number), phonenumbers.PhoneNumberFormat.INTERNATIONAL
        )
    except phonenumbers.NumberParseException:
        return number


def state(user) -> dict:
    """What the settings screen shows about WhatsApp for ``user``."""
    from . import preferences
    from .models import Channel

    profile = getattr(user, "student_profile", None)
    number = number_for(user)
    account = verified_account_number(user)
    return {
        "available": Channel.WHATSAPP in preferences.live_channels(),
        "number": number,
        "number_display": display(number) if number else "",
        "opted_in": opted_in(user),
        "opted_in_at": getattr(profile, "whatsapp_opted_in_at", None),
        # The account's verified sign-in number: offered as a one-tap choice,
        # and saved without a code because it is already proven.
        "account_number": account,
        "account_number_display": display(account) if account else "",
    }


def verified_account_number(user) -> str:
    """The number ``user`` signs in with, if it has been verified."""
    return user.phone_e164 if user.phone_e164 and user.phone_verified_at else ""


def send_test(user):
    """Send the general template to ``user`` now, so they can see it arrive.

    Recorded like any other notification. Returns ``(sent, error)``; the error
    is written for the user, the full reason is on the notification row.
    """
    from .models import Channel, Notification

    record = Notification.objects.create(
        recipient=user,
        channel=Channel.WHATSAPP,
        category=Notification.Category.ACCOUNT,
        template_key=GENERAL,
        subject="WhatsApp is connected",
        body="This is a test from Nasuru. Deadlines and other important updates will arrive here.",
        action_url="/ai/settings/notifications",
        attempts=1,
    )
    try:
        send(record)
    except (NotConfigured, Refused, Transient) as exc:
        record.status = Notification.Status.FAILED
        record.error = str(exc)[:2000]
        record.save(update_fields=["status", "error", "updated_at"])
        if isinstance(exc, Transient):
            return False, "WhatsApp didn't answer in time. Try again in a minute."
        if isinstance(exc, Refused):
            return (
                False,
                "WhatsApp couldn't deliver to this number. Check it's the number you use on WhatsApp.",
            )
        return False, "WhatsApp isn't available right now."
    record.status = Notification.Status.SENT
    record.sent_at = timezone.now()
    record.save(update_fields=["status", "sent_at", "updated_at"])
    return True, ""


def mask(number: str) -> str:
    """``+2348012345678`` → ``+234•••••5678``: enough for support, not a contact list."""
    return f"{number[:4]}{'•' * max(len(number) - 8, 0)}{number[-4:]}" if len(number) > 8 else "•••"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Config:
    api_key: str
    sender: str
    url: str
    templates: dict[str, str]

    @property
    def authorization(self) -> str:
        key = self.api_key.strip()
        return key if key.lower().startswith("zoho-") else f"Zoho-enczapikey {key}"


def config() -> Config | None:
    """Zoho settings, or None when WhatsApp through Zoho isn't set up."""
    api_key = getattr(settings, "ZOHO_WHATSAPP_API_KEY", "")
    sender = getattr(settings, "ZOHO_WHATSAPP_FROM", "")
    templates = {k: v for k, v in (getattr(settings, "ZOHO_WHATSAPP_TEMPLATES", None) or {}).items() if v}
    if not (api_key and sender and templates.get(GENERAL)):
        return None
    return Config(
        api_key=api_key,
        sender=sender,
        url=getattr(settings, "ZOHO_WHATSAPP_API_URL", "") or DEFAULT_URL,
        templates=templates,
    )


def is_configured() -> bool:
    return config() is not None


# ---------------------------------------------------------------------------
# Templates
# ---------------------------------------------------------------------------

GENERAL = "general"

#: Kind → the merge fields its Zoho template uses, in addition to ``name`` and
#: ``link`` which every template gets. The kind is ``Notification.template_key``
#: (or ``Delivery.template``), and the values come from its ``context``.
TEMPLATES: dict[str, tuple[str, ...]] = {
    GENERAL: ("title", "message"),
    "deadline": ("title", "organisation", "date", "days"),
    "document_expiry": ("document", "date", "days"),
    "follow_up": ("title", "organisation"),
    "document_rejected": ("item", "reason"),
    "document_verified": ("item",),
    "application_status": ("school", "status"),
    "payment_received": ("amount", "reference"),
}

_SPACES = re.compile(r"\s+")


def clean(value, limit: int = MAX_FIELD) -> str:
    """One line, no runs of spaces, never empty: Meta rejects template values
    with newlines, tabs or more than four spaces in a row, and empty values."""
    text = _SPACES.sub(" ", str(value if value is not None else "")).strip()
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text or "-"


def absolute(url: str) -> str:
    """A full link on the site (FRONTEND_BASE_URL, https://nasuru.com in
    production). The app lives under /ai, so relative paths go straight there
    rather than through a redirect: one tap from WhatsApp, one page load."""
    base = settings.FRONTEND_BASE_URL.rstrip("/")
    if url.startswith(("http://", "https://")):
        return url
    path = "/" + (url or "").lstrip("/")
    if path != "/ai" and not path.startswith("/ai/"):
        path = "/ai" + (path if path != "/" else "")
    return base + path


def render(notification, cfg: Config) -> tuple[str, dict[str, str]]:
    """The Zoho template key and merge values for ``notification``.

    Uses the notification's own template when one is configured and the
    context has every field it needs; otherwise the general template.
    """
    user = notification.recipient
    context = notification.context or {}
    base = {
        "name": clean(user.first_name or "there", 60),
        "link": clean(absolute(notification.action_url), 500),
    }
    kind = notification.template_key or ""
    fields = TEMPLATES.get(kind)
    if kind != GENERAL and fields and cfg.templates.get(kind) and all(context.get(f) for f in fields):
        return cfg.templates[kind], {**base, **{f: clean(context[f]) for f in fields}}
    return cfg.templates[GENERAL], {
        **base,
        "title": clean(notification.subject or "An update from Nasuru", 120),
        "message": clean(notification.body, MAX_MESSAGE),
    }


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def send(notification) -> str:
    """Send ``notification`` on WhatsApp. Returns Zoho's message id when it gives one."""
    cfg = config()
    if cfg is None:
        raise NotConfigured("WhatsApp through Zoho isn't configured (key, sender and general template).")
    user = notification.recipient
    to = number_for(user)
    if not to:
        raise NotConfigured("This account has no valid WhatsApp number.")
    if not opted_in(user):
        # Messaging without recorded consent risks the business account itself.
        raise NotConfigured("This account has not opted in to WhatsApp.")

    template_key, merge_info = render(notification, cfg)
    return _post(cfg, to, template_key, merge_info)


#: The kind whose Zoho template is an Authentication template (Meta's only
#: category allowed to carry a one-time code), and its merge field for the code.
OTP = "otp"


def code_message(code: str) -> tuple[str, str]:
    """The title and text of a sign-in code sent through the general template."""
    return (
        "Your Nasuru sign-in code",
        f"Your code is {code}. It expires in 10 minutes. Never share it with anyone, not even Nasuru staff.",
    )


def send_code(to: str, code: str) -> str:
    """Send a sign-in code to ``to`` (E.164). The person asked for it on this
    number a moment ago, so there is no opt-in to check.

    Uses the ``otp`` Authentication template when one is configured; until then
    the general template carries the code, so sign-in works from day one."""
    cfg = config()
    if cfg is None:
        raise NotConfigured("WhatsApp through Zoho isn't configured (key, sender and general template).")
    if cfg.templates.get(OTP):
        field = getattr(settings, "ZOHO_WHATSAPP_OTP_FIELD", "") or "code"
        return _post(cfg, to, cfg.templates[OTP], {field: code})
    title, message = code_message(code)
    return _post(
        cfg,
        to,
        cfg.templates[GENERAL],
        {"name": "there", "title": title, "message": message, "link": clean(absolute("/ai/login"), 500)},
    )


def _post(cfg: Config, to: str, template_key: str, merge_info: dict[str, str]) -> str:
    try:
        response = requests.post(
            cfg.url,
            headers={"Authorization": cfg.authorization, "Content-Type": "application/json"},
            json={"from": cfg.sender, "to": to, "template_key": template_key, "merge_info": merge_info},
            timeout=TIMEOUT,
        )
    except requests.RequestException as exc:
        raise Transient(f"Zoho WhatsApp unreachable: {type(exc).__name__}") from exc

    status = response.status_code
    body = _json(response)
    if status in (401, 403):
        logger.error("Zoho WhatsApp refused the API key (HTTP %s).", status)
        raise NotConfigured(f"Zoho refused the WhatsApp API key (HTTP {status}).")
    if status in (408, 425, 429) or status >= 500:
        raise Transient(f"Zoho WhatsApp HTTP {status}: {_summary(response, body)}")
    if status >= 400:
        raise Refused(f"Zoho refused the message (HTTP {status}): {_summary(response, body)}")
    error = _error_in(body)
    if error:
        raise Refused(f"Zoho refused the message: {error}")
    logger.info("WhatsApp %s sent to %s", template_key, mask(to))
    return _message_id(body)


def _json(response) -> object:
    try:
        return response.json()
    except ValueError:
        return None


def _summary(response, body) -> str:
    return (_error_in(body) or response.text or "")[:300]


def _error_in(body) -> str:
    """An error reported inside a 2xx body, in the shapes Zoho's APIs use."""
    if not isinstance(body, dict):
        return ""
    error = body.get("error")
    if error:
        if isinstance(error, dict):
            return str(error.get("message") or error.get("details") or error.get("code") or error)
        return str(error)
    if str(body.get("status", "")).lower() in {"error", "failure", "failed"}:
        return str(body.get("message") or body.get("status"))
    return ""


def _message_id(body) -> str:
    """Find a message id wherever Zoho put it (top level, ``data``, or a list)."""
    stack = [body]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key in ("message_id", "messageId", "request_id", "id"):
                if item.get(key):
                    return str(item[key])[:200]
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return ""
