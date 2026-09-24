"""Getting ledger rows onto the broker, and recovering what the broker lost.

Publishing is best effort by design. A publish that fails, or a message Redis
drops, is caught by the relay: any row that is ready but unpublished, or
published but unclaimed for too long, is published again. Publishing twice is
harmless, because the claim in :mod:`apps.taskq.worker` admits one runner.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import F, Min, Q
from django.utils import timezone

from .models import ClockTimestamp, TaskRun

logger = logging.getLogger(__name__)

State = TaskRun.State

# Arbitrary but fixed: the advisory lock that elects one relay leader.
RELAY_LOCK_KEY = 0x7A51_0001


def _setting(name: str, default):
    return getattr(settings, name, default)


def send_to_broker(task_id, queue: str, priority: int) -> None:
    """The only line that talks to Celery. Tests replace this function."""
    from .tasks import run_task

    run_task.apply_async(args=[str(task_id)], queue=queue, priority=priority)


def publish(task_id) -> bool:
    """Mark a ready row dispatched and send it. Returns True if it was sent."""
    now = timezone.now()
    marked = TaskRun.objects.filter(
        pk=task_id, state__in=[State.PENDING, State.FAILED], not_before__lte=ClockTimestamp()
    ).update(state=State.DISPATCHED, dispatched_at=now, updated_at=now)
    if not marked:
        return False  # already dispatched, claimed, finished or not yet due
    row = TaskRun.objects.filter(pk=task_id).values("queue", "priority").first()
    if row is None:  # pragma: no cover - deleted in between
        return False
    try:
        send_to_broker(task_id, row["queue"], row["priority"])
    except Exception:
        # The row stays dispatched; the relay re-sends it after the
        # redispatch window. Losing the broker never loses the task.
        logger.exception("Could not publish task %s; the relay will retry", task_id)
        return False
    return True


def queue_lag_seconds(queue: str) -> float:
    """Age of the oldest ready-but-unfinished task on ``queue``."""
    now = timezone.now()
    oldest = (
        TaskRun.objects.filter(
            queue=queue,
            state__in=[State.PENDING, State.DISPATCHED, State.FAILED],
            not_before__lte=ClockTimestamp(),
        )
        .aggregate(oldest=Min("not_before"))
        .get("oldest")
    )
    return max(0.0, (now - oldest).total_seconds()) if oldest else 0.0


def relay_once(batch: int | None = None) -> int:
    """Publish due rows and re-publish lost ones. Returns the number sent.

    ``FOR UPDATE SKIP LOCKED`` means two relays running at once (a failover, or
    the beat fallback overlapping the command) split the work rather than
    double-sending it.
    """
    batch = batch or _setting("TASKQ_RELAY_BATCH", 200)
    redispatch_after = timedelta(seconds=_setting("TASKQ_REDISPATCH_AFTER_SECONDS", 60))
    lag_limit = _setting("TASKQ_INTERACTIVE_LAG_LIMIT_SECONDS", 5)

    now = timezone.now()
    due = Q(state__in=[State.PENDING, State.FAILED], not_before__lte=ClockTimestamp()) | Q(
        state=State.DISPATCHED, dispatched_at__lt=now - redispatch_after
    )
    sent: list[tuple] = []
    with transaction.atomic():
        rows = TaskRun.objects.select_for_update(skip_locked=True).filter(due)
        # Backpressure (§10.4): ingest is catch-up work; it waits while users do.
        if queue_lag_seconds("interactive") > lag_limit:
            rows = rows.exclude(queue="ingest")
        picked = list(rows.order_by("priority", "not_before").values_list("pk", "queue", "priority")[:batch])
        if not picked:
            return 0
        TaskRun.objects.filter(pk__in=[p[0] for p in picked]).update(
            state=State.DISPATCHED, dispatched_at=now, updated_at=now
        )
        sent = picked

    count = 0
    for task_id, queue, priority in sent:
        try:
            send_to_broker(task_id, queue, priority)
            count += 1
        except Exception:
            logger.exception("Relay could not publish %s; will retry next window", task_id)
    return count


def sweep_expired_leases() -> int:
    """Recover tasks whose worker died mid-run.

    Their attempt was already counted at claim time. If that was the last one,
    the task is dead; otherwise it is due again now, and the relay sends it.
    """
    now = timezone.now()
    expired = TaskRun.objects.filter(state=State.RUNNING, lease_expires_at__lt=now)
    # Cancelled while running, then the worker died: the cancellation wins.
    cancelled = expired.filter(cancel_requested=True).update(
        state=State.CANCELLED, error="Cancelled; the worker was lost.", finished_at=now, updated_at=now
    )
    expired = expired.filter(cancel_requested=False)
    dead = expired.filter(attempts__gte=F("max_attempts")).update(
        state=State.DEAD,
        error="Lease expired on the final attempt: the worker was lost.",
        finished_at=now,
        updated_at=now,
    )
    retried = expired.filter(attempts__lt=F("max_attempts")).update(
        state=State.FAILED, not_before=now, error="Lease expired: the worker was lost.", updated_at=now
    )
    return cancelled + dead + retried


def relay_tick() -> dict:
    """One relay pass, if this process wins the leader lock for it.

    A transaction-scoped advisory lock: whoever holds it runs the pass; anyone
    else returns immediately. Used by the beat fallback; the long-running
    ``taskq_relay`` command holds a session lock instead.
    """
    with transaction.atomic():
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [RELAY_LOCK_KEY])
            if not cursor.fetchone()[0]:
                return {"leader": False}
        swept = sweep_expired_leases()
    return {"leader": True, "swept": swept, "sent": relay_once()}


def prune() -> dict:
    """Delete finished rows past their retention (§9)."""
    now = timezone.now()
    keep_succeeded = timedelta(days=_setting("TASKQ_KEEP_SUCCEEDED_DAYS", 14))
    keep_dead = timedelta(days=_setting("TASKQ_KEEP_DEAD_DAYS", 90))
    succeeded, _ = TaskRun.objects.filter(
        state__in=[State.SUCCEEDED, State.CANCELLED], finished_at__lt=now - keep_succeeded
    ).delete()
    dead, _ = TaskRun.objects.filter(state=State.DEAD, finished_at__lt=now - keep_dead).delete()
    return {"succeeded": succeeded, "dead": dead}
