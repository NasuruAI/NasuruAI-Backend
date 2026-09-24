"""Claiming and running one task (docs/nasuru-ai/job-queue.md §3.3–§3.6).

The Celery task is a shim around :func:`execute`. Everything that makes the
queue safe happens here, in Postgres:

* **Claim** is one conditional UPDATE. Twenty workers racing for the same row
  get one row back between them.
* **Fencing**: each claim raises ``lease_token``. A worker whose lease was taken
  over holds an old token, so its completion and its fenced writes match zero
  rows instead of overwriting the new owner's.
* **Effects** are recorded per step in the same transaction as the effect, so a
  retry resumes after the last committed step.
"""

from __future__ import annotations

import json
import logging
import random
import socket
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta

from django.db import connection, transaction
from django.utils import timezone

from apps.core.llm import LlmPermanentError, LlmTransientError

from . import registry
from .errors import Cancelled, LeaseLost, PermanentTaskError, TransientTaskError, UnknownTaskKind, Waiting
from .models import EffectLedger, TaskRun

logger = logging.getLogger(__name__)

State = TaskRun.State

# clock_timestamp(), not now(): now() is the start of the current transaction,
# which can be arbitrarily old inside a long transaction, and would make a due
# task look early. Due-ness is always judged by the database clock: a task
# enqueued to run now takes its not_before from it too (apps.taskq.api), so
# skew between the app servers' clocks and Postgres can't make it look early.
_CLAIM_SQL = """
UPDATE taskq_taskrun
SET state = 'running',
    lease_token = lease_token + 1,
    lease_owner = %(worker)s,
    lease_expires_at = clock_timestamp() + make_interval(secs => %(lease)s),
    attempts = attempts + 1,
    started_at = COALESCE(started_at, clock_timestamp()),
    updated_at = clock_timestamp()
WHERE id = %(id)s
  AND not_before <= clock_timestamp()
  AND cancel_requested = false
  AND (
        state IN ('pending', 'dispatched', 'failed')
     OR (state = 'running' AND lease_expires_at < clock_timestamp())
  )
RETURNING lease_token, attempts, max_attempts, payload, kind, owner_id
"""


def default_worker_name() -> str:
    return f"{socket.gethostname()}"


@dataclass
class TaskContext:
    """What a handler receives. All writes should go through ``step`` or
    ``fenced_atomic`` so a zombie worker can never commit after takeover."""

    id: uuid.UUID
    kind: str
    payload: dict
    attempts: int
    max_attempts: int
    token: int
    lease_seconds: int
    owner_id: uuid.UUID | None = None

    @property
    def is_last_attempt(self) -> bool:
        return self.attempts >= self.max_attempts

    @contextmanager
    def fenced_atomic(self):
        """A transaction that proves, and holds, our ownership until commit.

        ``SELECT … FOR UPDATE`` locks the task row. A takeover's claim waits on
        that lock, so our writes commit before the takeover or not at all.
        """
        with transaction.atomic():
            owned = (
                TaskRun.objects.select_for_update()
                .filter(pk=self.id, lease_token=self.token, state=State.RUNNING)
                .exists()
            )
            if not owned:
                raise LeaseLost(str(self.id))
            yield

    def step(self, name: str, fn):
        """Run ``fn`` once per (task, step), across every retry of this task.

        Returns ``fn``'s result — stored as JSON, so it must be serialisable —
        or the stored result when the step already committed.
        """
        done = EffectLedger.objects.filter(task_id=self.id, step=name).first()
        if done is not None:
            return done.result
        with self.fenced_atomic():
            result = fn()
            EffectLedger.objects.create(task_id=self.id, step=name, result=result)
        return result

    def done(self, name: str) -> bool:
        """Whether step ``name`` already committed (so its inputs needn't be
        prepared again). For work that must happen *outside* the step's
        transaction, like writing an access-log row that must survive the
        step failing."""
        return EffectLedger.objects.filter(task_id=self.id, step=name).exists()

    def heartbeat(self) -> None:
        """Extend the lease. Call every ``lease_seconds / 3`` in long tasks.

        Raises :class:`LeaseLost` if another worker owns the task now, and
        :class:`Cancelled` if somebody cancelled it.
        """
        now = timezone.now()
        extended = TaskRun.objects.filter(pk=self.id, lease_token=self.token, state=State.RUNNING).update(
            lease_expires_at=now + timedelta(seconds=self.lease_seconds), updated_at=now
        )
        if not extended:
            raise LeaseLost(str(self.id))
        if TaskRun.objects.filter(pk=self.id, cancel_requested=True).exists():
            raise Cancelled(str(self.id))

    def set_progress(self, **values) -> None:
        """Merge ``values`` into the progress clients poll. Not fenced: stale
        progress from a zombie is harmless and is overwritten by the owner."""
        row = (
            TaskRun.objects.filter(pk=self.id, lease_token=self.token)
            .values_list("progress", flat=True)
            .first()
        )
        if row is None:
            return
        merged = {**(row or {}), **values}
        TaskRun.objects.filter(pk=self.id, lease_token=self.token).update(
            progress=merged, updated_at=timezone.now()
        )


def claim(task_id, worker: str, lease_seconds: int):
    with connection.cursor() as cursor:
        task_uuid = task_id if isinstance(task_id, uuid.UUID) else uuid.UUID(str(task_id))
        cursor.execute(_CLAIM_SQL, {"id": task_uuid, "worker": worker[:128], "lease": lease_seconds})
        return cursor.fetchone()


def backoff_seconds(spec: registry.TaskSpec, attempts: int) -> float:
    """Full jitter, with a one-second floor so a retry is never instant."""
    ceiling = min(spec.backoff_cap, spec.backoff_base * (2**attempts))
    return max(1.0, random.uniform(0, ceiling))  # noqa: S311 - retry jitter, not a secret


def execute(task_id, worker: str | None = None) -> str:
    """Claim and run one task. Returns what happened, for logs and tests."""
    worker = worker or default_worker_name()
    row = TaskRun.objects.filter(pk=task_id).values("kind").first()
    if row is None:
        return "missing"
    try:
        spec = registry.get(row["kind"])
    except UnknownTaskKind as exc:
        now = timezone.now()
        TaskRun.objects.filter(pk=task_id, state__in=TaskRun.ACTIVE_STATES).exclude(
            state=State.RUNNING
        ).update(state=State.DEAD, error=str(exc), finished_at=now, updated_at=now)
        return "dead"

    claimed = claim(task_id, worker, spec.lease_seconds)
    if claimed is None:
        return "skipped"  # someone else has it, it's finished, or not due yet
    token, attempts, max_attempts, payload, kind, owner_id = claimed
    if isinstance(payload, str):
        # Django tells psycopg not to decode jsonb (JSONField decodes its own),
        # so a raw cursor hands the payload back as text.
        payload = json.loads(payload)
    ctx = TaskContext(
        id=task_id,
        kind=kind,
        payload=payload or {},
        attempts=attempts,
        max_attempts=max_attempts,
        token=token,
        lease_seconds=spec.lease_seconds,
        owner_id=owner_id,
    )

    try:
        result = spec.handler(ctx)
    except LeaseLost:
        logger.warning("Task %s lost its lease mid-run; the new owner continues", task_id)
        return "lease_lost"
    except Cancelled:
        return _finish(ctx, State.CANCELLED, error="Cancelled while running.")
    except Waiting as waiting:
        return _wait(ctx, waiting)
    except Exception as exc:  # noqa: BLE001 - every failure is classified below
        return _fail(ctx, spec, exc)
    return _finish(ctx, State.SUCCEEDED, result=result)


def _finish(ctx: TaskContext, state: str, result=None, error: str = "") -> str:
    now = timezone.now()
    updated = TaskRun.objects.filter(pk=ctx.id, lease_token=ctx.token, state=State.RUNNING).update(
        state=state,
        result=result,
        error=error[:4000],
        lease_owner="",
        lease_expires_at=None,
        finished_at=now,
        updated_at=now,
    )
    return state if updated else "lease_lost"


def _wait(ctx: TaskContext, waiting: Waiting) -> str:
    now = timezone.now()
    # Give the attempt back: waiting on another task is not a failure.
    updated = TaskRun.objects.filter(pk=ctx.id, lease_token=ctx.token, state=State.RUNNING).update(
        state=State.FAILED,
        attempts=max(0, ctx.attempts - 1),
        not_before=now + timedelta(seconds=waiting.seconds),
        lease_owner="",
        lease_expires_at=None,
        updated_at=now,
    )
    return "waiting" if updated else "lease_lost"


def _is_permanent(exc: Exception) -> bool:
    return isinstance(exc, (PermanentTaskError, LlmPermanentError))


def _retry_after(exc: Exception) -> float | None:
    if isinstance(exc, (TransientTaskError, LlmTransientError)):
        return exc.retry_after
    return None


def _fail(ctx: TaskContext, spec: registry.TaskSpec, exc: Exception) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if _is_permanent(exc) or ctx.attempts >= ctx.max_attempts:
        logger.error("Task %s (%s) is dead after %s attempts: %s", ctx.id, ctx.kind, ctx.attempts, message)
        return _finish(ctx, State.DEAD, error=message)

    delay = backoff_seconds(spec, ctx.attempts)
    retry_after = _retry_after(exc)
    if retry_after:
        delay = max(delay, retry_after)
    now = timezone.now()
    updated = TaskRun.objects.filter(pk=ctx.id, lease_token=ctx.token, state=State.RUNNING).update(
        state=State.FAILED,
        not_before=now + timedelta(seconds=delay),
        error=message[:4000],
        lease_owner="",
        lease_expires_at=None,
        updated_at=now,
    )
    logger.warning(
        "Task %s (%s) failed attempt %s; retrying in %.1fs: %s",
        ctx.id,
        ctx.kind,
        ctx.attempts,
        delay,
        message,
    )
    return "retry" if updated else "lease_lost"
