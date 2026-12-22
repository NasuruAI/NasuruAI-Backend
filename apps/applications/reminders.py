"""Deadline reminders for Study applications.

An application started from Study is open until it is submitted; until then the
student is reminded before the programme's application deadline, on every
channel they chose (email, push, WhatsApp, Telegram, and always in-app).

Everything goes through the exactly-once ledger (``apps.notify``), keyed by
application, deadline date and threshold, so the daily run and the moment an
application is created can both schedule without ever sending twice. A moved
deadline gets new keys and the old date's unsent reminders are dropped; a
submitted, withdrawn or closed application has its unsent reminders dropped.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.utils import timezone

from apps.notify import services as notify
from apps.notify.models import Delivery

from .models import Application

#: Days before the deadline. The nearest one already passed is sent at once,
#: so an application started 5 days out still hears about it today.
OFFSETS = (30, 14, 7, 3, 1)
REMINDER_HOUR = 9
OPEN = {Application.Status.DRAFT, Application.Status.PREPARING, Application.Status.READY_TO_SUBMIT}
PREFIX = "study-deadline"


def _key_prefix(application) -> str:
    return f"{PREFIX}:{application.pk}:"


def _morning(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(REMINDER_HOUR, 0)))


def _days(n: int) -> str:
    return "1 day" if n == 1 else f"{n} days"


def deadline_for(application) -> date | None:
    programme = application.programme
    return programme.application_deadline if programme is not None else None


def _is_open(application) -> bool:
    return application.status in OPEN and application.archived_at is None


def cancel(application) -> int:
    """Drop every unsent reminder for ``application``."""
    return notify.suppress(_key_prefix(application))


def sync(application, today: date | None = None) -> int:
    """Bring ``application``'s reminders in line with its deadline and status.

    Returns how many reminders were scheduled (already-scheduled ones count:
    the ledger ignores them, so calling this again is harmless).
    """
    today = today or timezone.localdate()
    deadline = deadline_for(application)
    if not _is_open(application) or deadline is None or deadline < today:
        cancel(application)
        return 0

    prefix = _key_prefix(application)
    current = f"{prefix}{deadline}:"
    # A moved deadline: the old date's reminders would be wrong now.
    Delivery.objects.filter(dedupe_key__startswith=prefix, state=Delivery.State.QUEUED).exclude(
        dedupe_key__startswith=current
    ).update(state=Delivery.State.SUPPRESSED, updated_at=timezone.now())

    days_left = (deadline - today).days
    now = timezone.now()
    plan: list[tuple[int, int, datetime]] = []  # (threshold, days shown, when)
    for offset in OFFSETS:
        when = _morning(deadline - timedelta(days=offset))
        if when > now:
            plan.append((offset, offset, when))
    passed = [o for o in OFFSETS if o >= days_left and _morning(deadline - timedelta(days=o)) <= now]
    if passed:
        # Keyed by the threshold, so tomorrow's run finds it already sent.
        plan.append((min(passed), days_left, now))

    user = application.student.user
    school = application.school.name
    programme = application.programme.name if application.programme else school
    for threshold, shown, when in plan:
        left = "today" if shown == 0 else f"in {_days(shown)}"
        notify.schedule(
            user,
            key=f"{current}d{threshold}",
            category="deadline",
            subject=f"{programme}: applications close {left}",
            body=(
                f"Applications for {programme} at {school} close on {deadline:%d %B %Y}. "
                "Finish your checklist and submit before then."
            ),
            action_url=f"/ai/my-application/{application.pk}",
            send_at=when,
            template="deadline",
            context={
                "title": programme,
                "organisation": school,
                "date": f"{deadline:%d %B %Y}",
                "days": "0" if shown == 0 else str(shown),
            },
        )
    return len(plan)


def schedule_all(today: date | None = None) -> dict:
    """Beat, daily: every open Study application with a deadline ahead, and
    clean-up for applications that closed since their reminders were queued."""
    today = today or timezone.localdate()
    scheduled = 0
    open_apps = Application.objects.select_related("student__user", "programme", "school").filter(
        status__in=OPEN, archived_at__isnull=True, programme__application_deadline__gte=today
    )
    for application in open_apps:
        scheduled += sync(application, today)

    queued = Delivery.objects.filter(
        dedupe_key__startswith=f"{PREFIX}:", state=Delivery.State.QUEUED
    ).values_list("dedupe_key", flat=True)
    ids = {key.split(":")[1] for key in queued}
    cancelled = 0
    if ids:
        open_ids = {str(pk) for pk in open_apps.filter(pk__in=ids).values_list("pk", flat=True)}
        for stale in ids - open_ids:
            cancelled += notify.suppress(f"{PREFIX}:{stale}:")
    return {"scheduled": scheduled, "cancelled": cancelled}
