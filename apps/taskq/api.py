"""What the rest of the codebase calls: enqueue, cancel, replay, drain.

``enqueue`` must be called inside the transaction that makes the change needing
the work. The task row commits with that change or not at all — the
transactional outbox (docs/nasuru-ai/job-queue.md §3.2).
"""

from __future__ import annotations

import functools
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta

from django.db import IntegrityError, transaction
from django.utils import timezone

from . import registry
from .models import ClockTimestamp, TaskRun

logger = logging.getLogger(__name__)

State = TaskRun.State


@dataclass(frozen=True)
class Enqueued:
    id: uuid.UUID
    created: bool  # False when the call joined work already in flight


def enqueue(
    kind: str,
    payload: dict | None = None,
    *,
    delay: timedelta | float | None = None,
    run_at: datetime | None = None,
    singleflight_key: str | None = None,
    coalesce_key: str | None = None,
    priority: int | None = None,
    owner=None,
    subject: str = "",
    trace_id: str = "",
) -> Enqueued:
    """Record a task, or join the equivalent one already in flight.

    * ``singleflight_key``: work whose result doesn't depend on who asked. One
      run at a time per key, including while it runs or waits to retry (§5).
    * ``coalesce_key``: work that must reflect the latest inputs. Joins a run
      that has not started; a running one gets a fresh follow-up (§4.1).
    """
    if singleflight_key and coalesce_key:
        raise ValueError("Use either singleflight_key or coalesce_key, not both.")
    spec = registry.get(kind)

    now = timezone.now()
    if run_at is not None:
        not_before = run_at
    elif delay is not None:
        not_before = now + (delay if isinstance(delay, timedelta) else timedelta(seconds=delay))
    else:
        not_before = now

    for _ in range(5):
        row = TaskRun(
            kind=kind,
            queue=spec.queue,
            payload=payload or {},
            priority=spec.priority if priority is None else priority,
            not_before=not_before,
            singleflight_key=singleflight_key,
            coalesce_key=coalesce_key,
            max_attempts=spec.max_attempts,
            owner=owner,
            subject=subject[:128],
            trace_id=trace_id[:64],
        )
        with transaction.atomic():
            # ON CONFLICT DO NOTHING against both partial unique indexes. If an
            # equivalent row is uncommitted in another transaction, Postgres
            # waits for it, so the answer below is never a guess.
            TaskRun.objects.bulk_create([row], ignore_conflicts=True)
            inserted = TaskRun.objects.filter(pk=row.pk).exists()
            if inserted and not_before <= now:
                # "Now" by the database clock, which is the clock that decides due-ness.
                TaskRun.objects.filter(pk=row.pk).update(not_before=ClockTimestamp())

        if inserted:
            if not_before <= now:
                transaction.on_commit(functools.partial(_publish, row.pk))
            return Enqueued(row.pk, True)

        existing = _find_in_flight(singleflight_key, coalesce_key)
        if existing is not None:
            return Enqueued(existing, False)
        # The conflicting run finished between our insert and our lookup.
        # Its key is free again: try once more.
    raise RuntimeError(f"Could not enqueue {kind!r}: key kept changing hands.")


def _find_in_flight(singleflight_key: str | None, coalesce_key: str | None) -> uuid.UUID | None:
    if singleflight_key:
        return (
            TaskRun.objects.filter(singleflight_key=singleflight_key, state__in=TaskRun.ACTIVE_STATES)
            .values_list("pk", flat=True)
            .first()
        )
    if coalesce_key:
        return (
            TaskRun.objects.filter(coalesce_key=coalesce_key, state__in=TaskRun.UNSTARTED_STATES)
            .values_list("pk", flat=True)
            .first()
        )
    return None


def _publish(task_id) -> None:
    from .dispatch import publish

    publish(task_id)


def cancel(task_id) -> bool:
    """Cancel a task that has not finished. A running task stops at its next
    heartbeat; the others stop now. Returns False if it had already finished."""
    now = timezone.now()
    stopped = TaskRun.objects.filter(
        pk=task_id, state__in=[State.PENDING, State.DISPATCHED, State.FAILED]
    ).update(state=State.CANCELLED, finished_at=now, updated_at=now)
    if stopped:
        return True
    return bool(
        TaskRun.objects.filter(pk=task_id, state=State.RUNNING).update(cancel_requested=True, updated_at=now)
    )


def replay(task_id) -> bool:
    """Put a dead or cancelled task back in the queue (US-604).

    Steps that already committed are skipped on the re-run, because the effect
    ledger survives. Returns False if the task isn't replayable, or if an
    equivalent single-flight task is already in flight.
    """
    now = timezone.now()
    try:
        with transaction.atomic():
            updated = TaskRun.objects.filter(pk=task_id, state__in=[State.DEAD, State.CANCELLED]).update(
                state=State.PENDING,
                attempts=0,
                not_before=now,
                error="",
                cancel_requested=False,
                finished_at=None,
                updated_at=now,
            )
    except IntegrityError:
        return False
    if updated:
        transaction.on_commit(lambda: _publish(task_id))
    return bool(updated)


def drain(max_tasks: int = 1000, worker: str = "drain") -> int:
    """Run every ready task in this process until none remain.

    For tests and management commands, not production. It uses the same claim
    and execution path as a real worker, so what passes here passes there.
    """
    from .worker import execute

    ran = 0
    while ran < max_tasks:
        ready = list(
            TaskRun.objects.filter(
                state__in=[State.PENDING, State.DISPATCHED, State.FAILED], not_before__lte=ClockTimestamp()
            )
            .order_by("priority", "not_before", "created_at")
            .values_list("pk", flat=True)[:50]
        )
        if not ready:
            break
        outcomes = [execute(task_id, worker=worker) for task_id in ready]
        ran += len(ready)
        if all(outcome == "skipped" for outcome in outcomes):
            break  # nothing claimable this round (another worker has them): don't spin
    return ran
