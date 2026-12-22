"""Scheduling and sending, exactly once per channel (job-queue.md §8).

1. **Schedule**: :func:`schedule` inserts one ledger row per channel with
   ``ON CONFLICT DO NOTHING`` on ``(dedupe_key, channel)``. Scheduling twice
   (a double-fired beat, a retried task) adds nothing.
2. **Send**: :func:`claim` flips ``queued → sending`` with a conditional
   update, so one sender wins; the provider is called; the row becomes
   ``sent``. Preferences, quiet hours and the daily cap are applied *here*, at
   send time, so a changed setting takes effect at once.
3. **Crash between the provider accepting and our commit**: the row is stuck
   in ``sending``. :func:`sweep` resends it once, marked
   ``uncertain_resend`` so the rate is measured, never a second time.
4. **Rescheduling**: :func:`suppress` marks unsent rows for a key prefix
   ``suppressed``; new keys carry the new date. Sent rows are never repeated.

Honest limit: without a provider idempotency key, a crash in step 3's window
can still produce one duplicate. The design narrows it to that window and counts it.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.notifications import preferences as agency_preferences
from apps.notifications import providers as agency_providers
from apps.notifications import whatsapp
from apps.notifications.models import Channel as AgencyChannel
from apps.notifications.models import Notification
from apps.taskq.api import enqueue

from . import push
from .models import Category, Channel, Delivery, Device, Preference

logger = logging.getLogger(__name__)

#: Before a candidate touches anything. In-app is always on: it's the record.
#: WhatsApp is on for what matters, but only reaches people who added a number
#: and opted in (``reachable``). Daily job digests and task updates stay off
#: WhatsApp unless the candidate switches them on: each message is a paid template.
DEFAULTS: dict[str, set[str]] = {
    Category.DEADLINE: {Channel.PUSH, Channel.EMAIL, Channel.WHATSAPP, Channel.TELEGRAM},
    Category.FOLLOW_UP: {Channel.PUSH, Channel.WHATSAPP},
    Category.JOB_ALERT: {Channel.PUSH},
    Category.RULE_CHANGE: {Channel.PUSH, Channel.EMAIL, Channel.WHATSAPP},
    Category.TASK: {Channel.PUSH},
    Category.ACCOUNT: {Channel.EMAIL, Channel.WHATSAPP},
}
#: Account messages always go by email, whatever the preferences say.
ALWAYS_EMAIL = {Category.ACCOUNT}
CHOOSABLE = [Channel.PUSH, Channel.EMAIL, Channel.WHATSAPP, Channel.TELEGRAM]
MAX_ATTEMPTS = 4
STUCK_AFTER = timedelta(minutes=5)
_AGENCY_CATEGORY: dict[str, str] = {
    Category.DEADLINE: Notification.Category.APPLICATION,
    Category.FOLLOW_UP: Notification.Category.APPLICATION,
    Category.TASK: Notification.Category.APPLICATION,
    Category.ACCOUNT: Notification.Category.ACCOUNT,
}


def daily_cap() -> int:
    return getattr(settings, "NOTIFY_DAILY_CAP", 10)


# ---------------------------------------------------------------------------
# Where a message may go
# ---------------------------------------------------------------------------


def wants(user, category: str, channel: str) -> bool:
    if channel == Channel.IN_APP:
        return True
    if category in ALWAYS_EMAIL and channel == Channel.EMAIL:
        return True
    stored = (
        Preference.objects.filter(user=user, category=category, channel=channel)
        .values_list("enabled", flat=True)
        .first()
    )
    return stored if stored is not None else channel in DEFAULTS.get(category, set())


def reachable(user, channel: str) -> bool:
    if channel == Channel.IN_APP:
        return True
    if channel == Channel.PUSH:
        return push.is_configured() and Device.objects.filter(user=user, enabled=True).exists()
    if channel not in agency_preferences.live_channels():
        return False
    return agency_preferences.is_reachable(user, channel)


def channels_for(user, category: str) -> list[str]:
    return [str(Channel.IN_APP)] + [c for c in CHOOSABLE if wants(user, category, c) and reachable(user, c)]


# ---------------------------------------------------------------------------
# Scheduling
# ---------------------------------------------------------------------------


def schedule(
    user,
    *,
    key: str,
    category: str,
    body: str,
    subject: str = "",
    action_url: str = "",
    send_at: datetime | None = None,
    urgent: bool = False,
    template: str = "",
    context: dict | None = None,
) -> list[str]:
    """Queue ``body`` for every channel the user can and wants to receive it on.
    Idempotent per (key, channel). Returns the channels chosen.

    ``template`` and ``context`` let WhatsApp use the approved template for this
    kind of message (``apps.notifications.whatsapp.TEMPLATES``); without them
    it goes out on the general template, built from ``subject`` and ``body``."""
    chosen = channels_for(user, category)
    rows = [
        Delivery(
            dedupe_key=key[:200],
            channel=channel,
            recipient=user,
            category=category,
            urgent=urgent,
            subject=subject[:200],
            body=body,
            action_url=action_url[:500],
            template=template[:40],
            context={k: str(v) for k, v in (context or {}).items()},
            not_before=send_at or timezone.now(),
        )
        for channel in chosen
    ]
    Delivery.objects.bulk_create(rows, ignore_conflicts=True)
    return chosen


def suppress(key_prefix: str) -> int:
    """Stop everything not yet sent under ``key_prefix`` (e.g. a moved deadline)."""
    return Delivery.objects.filter(dedupe_key__startswith=key_prefix, state=Delivery.State.QUEUED).update(
        state=Delivery.State.SUPPRESSED, updated_at=timezone.now()
    )


def dispatch_due(limit: int = 500) -> int:
    """Hand due rows to the durable queue. A row already in flight joins its task."""
    due = list(
        Delivery.objects.filter(state=Delivery.State.QUEUED, not_before__lte=timezone.now())
        .order_by("not_before")
        .values_list("pk", flat=True)[:limit]
    )
    with transaction.atomic():
        for delivery_id in due:
            enqueue(
                "notify.send",
                {"delivery_id": str(delivery_id)},
                singleflight_key=f"notify.send:{delivery_id}",
            )
    return len(due)


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------


def claim(delivery_id) -> Delivery | None:
    now = timezone.now()
    won = Delivery.objects.filter(pk=delivery_id, state=Delivery.State.QUEUED, not_before__lte=now).update(
        state=Delivery.State.SENDING, sending_since=now, attempts=F("attempts") + 1, updated_at=now
    )
    return Delivery.objects.select_related("recipient").get(pk=delivery_id) if won else None


def _release(delivery: Delivery, when: datetime, *, error: str = "") -> str:
    Delivery.objects.filter(pk=delivery.pk, state=Delivery.State.SENDING).update(
        state=Delivery.State.QUEUED,
        not_before=when,
        sending_since=None,
        error=error[:500],
        updated_at=timezone.now(),
    )
    return "deferred"


def _finish(delivery: Delivery, state: str, *, message_id: str = "", error: str = "") -> str:
    now = timezone.now()
    Delivery.objects.filter(pk=delivery.pk, state=Delivery.State.SENDING).update(
        state=state,
        sent_at=now if state == Delivery.State.SENT else None,
        provider_message_id=message_id[:200],
        error=error[:500],
        sending_since=None,
        updated_at=now,
    )
    return state


def _quiet_end(user) -> datetime:
    """When this user's quiet hours end (local time), from now."""
    profile = getattr(user, "student_profile", None)
    end = getattr(profile, "quiet_hours_end", None) or time(7, 0)
    local = timezone.localtime()
    candidate = local.replace(hour=end.hour, minute=end.minute, second=0, microsecond=0)
    return candidate if candidate > local else candidate + timedelta(days=1)


def _tomorrow_morning() -> datetime:
    local = timezone.localtime()
    return (local + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)


def _policy(delivery: Delivery) -> str | None:
    """Applied at send time. Returns the outcome if the row shouldn't go now."""
    user = delivery.recipient
    if not wants(user, delivery.category, delivery.channel):
        return _finish(delivery, Delivery.State.SUPPRESSED, error="Switched off in preferences.")
    if delivery.channel == Channel.IN_APP or delivery.urgent:
        return None
    if agency_preferences.in_quiet_hours(user):
        return _release(delivery, _quiet_end(user))
    start = timezone.localtime().replace(hour=0, minute=0, second=0, microsecond=0)
    sent_today = Delivery.objects.filter(
        recipient=user, channel=delivery.channel, urgent=False, state=Delivery.State.SENT, sent_at__gte=start
    ).count()
    if sent_today >= daily_cap():
        return _release(delivery, _tomorrow_morning())
    return None


def _inbox(delivery: Delivery, channel: str, status: str) -> Notification:
    return Notification.objects.create(
        recipient=delivery.recipient,
        channel=channel,
        category=_AGENCY_CATEGORY.get(delivery.category, Notification.Category.SYSTEM),
        subject=delivery.subject,
        body=delivery.body,
        action_url=delivery.action_url,
        status=status,
        template_key=delivery.template,
        context={**delivery.context, "nasuru_delivery": str(delivery.pk), "category": delivery.category},
        sent_at=timezone.now() if status == Notification.Status.SENT else None,
    )


def _provide(delivery: Delivery) -> str:
    """Call the provider. Returns a message id (may be empty)."""
    if delivery.channel == Channel.IN_APP:
        return str(_inbox(delivery, AgencyChannel.IN_APP, Notification.Status.SENT).pk)
    if delivery.channel == Channel.PUSH:
        return push.send(delivery, list(Device.objects.filter(user=delivery.recipient, enabled=True)))
    record = _inbox(delivery, delivery.channel, Notification.Status.QUEUED)
    agency_providers.send(record)
    Notification.objects.filter(pk=record.pk).update(status=Notification.Status.SENT, sent_at=timezone.now())
    return str(record.pk)


def send(delivery_id) -> str:
    delivery = claim(delivery_id)
    if delivery is None:
        return "not claimed"  # sent, suppressed, not due, or another sender has it
    deferred = _policy(delivery)
    if deferred:
        return deferred
    try:
        message_id = _provide(delivery)
    except agency_providers.ChannelNotConfigured as exc:
        return _finish(delivery, Delivery.State.FAILED, error=str(exc))
    except Exception as exc:  # noqa: BLE001 - every provider's failures are transient here
        if delivery.attempts >= MAX_ATTEMPTS:
            return _finish(delivery, Delivery.State.FAILED, error=str(exc))
        backoff = timedelta(minutes=2**delivery.attempts)
        return _release(delivery, timezone.now() + backoff, error=str(exc))
    return _finish(delivery, Delivery.State.SENT, message_id=message_id)


def sweep() -> dict:
    """Rows stuck in ``sending`` (a worker died mid-send): resend once, measured."""
    cutoff = timezone.now() - STUCK_AFTER
    stuck = Delivery.objects.filter(state=Delivery.State.SENDING, sending_since__lt=cutoff)
    gave_up = stuck.filter(uncertain_resend=True).update(
        state=Delivery.State.FAILED,
        error="Stuck twice while sending; not resent again.",
        updated_at=timezone.now(),
    )
    resent = stuck.filter(uncertain_resend=False).update(
        state=Delivery.State.QUEUED,
        uncertain_resend=True,
        sending_since=None,
        not_before=timezone.now(),
        updated_at=timezone.now(),
    )
    if resent:
        logger.warning("notify_uncertain_resend_total += %s", resent)
    return {"resent": resent, "failed": gave_up}


# ---------------------------------------------------------------------------
# The candidate's settings
# ---------------------------------------------------------------------------


def register_device(user, *, token: str, platform: str, app_version: str = "") -> Device:
    device, _ = Device.objects.update_or_create(
        token=token,
        defaults={
            "user": user,
            "platform": platform,
            "app_version": app_version,
            "enabled": True,
            "last_seen_at": timezone.now(),
        },
    )
    return device


def describe(user) -> dict:
    return {
        "channels": [
            {"channel": c, "label": Channel(c).label, "connected": reachable(user, c)} for c in CHOOSABLE
        ],
        "categories": [
            {
                "category": cat,
                "label": Category(cat).label,
                "always_email": cat in ALWAYS_EMAIL,
                "channels": {c: wants(user, cat, c) for c in CHOOSABLE},
            }
            for cat in Category.values
        ],
        "quiet_hours": {
            "start": getattr(getattr(user, "student_profile", None), "quiet_hours_start", None),
            "end": getattr(getattr(user, "student_profile", None), "quiet_hours_end", None),
        },
        "daily_cap": daily_cap(),
        "whatsapp": whatsapp.state(user),
    }


def set_preference(user, category: str, channel: str, enabled: bool) -> None:
    if channel not in CHOOSABLE:
        raise ValueError(f"{channel} isn't a channel you can choose.")
    if category in ALWAYS_EMAIL and channel == Channel.EMAIL and not enabled:
        raise ValueError("Account and subscription emails can't be switched off.")
    Preference.objects.update_or_create(
        user=user, category=category, channel=channel, defaults={"enabled": enabled}
    )
