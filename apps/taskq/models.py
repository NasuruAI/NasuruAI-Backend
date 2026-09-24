"""The task ledger (docs/nasuru-ai/job-queue.md §3).

Postgres is the source of truth for work; the broker only carries "go look at
row X". Every guarantee in that document is enforced here, by a constraint or a
conditional UPDATE, rather than by a check in Python.
"""

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone


class ClockTimestamp(models.Func):
    """The database's own clock, *now* (not the transaction's start). Every
    "is this task due?" question is asked of this one clock, so skew between
    app servers and Postgres can't make a due task look early."""

    template = "clock_timestamp()"
    output_field = models.DateTimeField()


class TaskRun(models.Model):
    class State(models.TextChoices):
        PENDING = "pending", "Pending"  # written, not yet published
        DISPATCHED = "dispatched", "Dispatched"  # published to the broker
        RUNNING = "running", "Running"  # claimed under a lease
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed, will retry"  # waiting for not_before
        DEAD = "dead", "Dead"  # attempts exhausted or permanent error
        CANCELLED = "cancelled", "Cancelled"

    # States in which a single-flight key is taken. ``failed`` counts: a failed
    # run is waiting to retry, and a second copy would duplicate its work.
    ACTIVE_STATES = (State.PENDING, State.DISPATCHED, State.RUNNING, State.FAILED)
    # States in which a coalesce key is taken: the run has not read its inputs
    # yet, so a newer request can safely join it (§4.1).
    UNSTARTED_STATES = (State.PENDING, State.DISPATCHED)
    FINISHED_STATES = (State.SUCCEEDED, State.DEAD, State.CANCELLED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=64, db_index=True)
    queue = models.CharField(max_length=32)
    payload = models.JSONField(default=dict, blank=True)
    state = models.CharField(max_length=16, choices=State.choices, default=State.PENDING)
    priority = models.SmallIntegerField(default=5, help_text="0 is most urgent, 9 least.")
    not_before = models.DateTimeField(default=timezone.now)

    # NULL, not "", on purpose: Postgres treats NULLs as distinct in a unique
    # index, so the many tasks without a key never conflict with each other.
    singleflight_key = models.CharField(max_length=200, null=True, blank=True)  # noqa: DJ001
    coalesce_key = models.CharField(max_length=200, null=True, blank=True)  # noqa: DJ001

    attempts = models.PositiveSmallIntegerField(default=0)
    max_attempts = models.PositiveSmallIntegerField(default=5)
    lease_token = models.BigIntegerField(default=0, help_text="Fencing token; rises on every claim.")
    lease_owner = models.CharField(max_length=128, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)
    cancel_requested = models.BooleanField(default=False)

    progress = models.JSONField(default=dict, blank=True)
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="+",
        help_text="The user who may see this task's progress through the API.",
    )
    subject = models.CharField(max_length=128, blank=True, db_index=True)
    trace_id = models.CharField(max_length=64, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=["state", "not_before"], name="taskrun_ready"),
            models.Index(fields=["state", "lease_expires_at"], name="taskrun_leases"),
            models.Index(fields=["state", "dispatched_at"], name="taskrun_dispatched"),
            models.Index(fields=["queue", "state", "not_before"], name="taskrun_queue_lag"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["singleflight_key"],
                condition=Q(state__in=["pending", "dispatched", "running", "failed"]),
                name="one_inflight_per_singleflight_key",
            ),
            models.UniqueConstraint(
                fields=["coalesce_key"],
                condition=Q(state__in=["pending", "dispatched"]),
                name="one_unstarted_per_coalesce_key",
            ),
            models.CheckConstraint(
                condition=Q(priority__gte=0, priority__lte=9), name="taskrun_priority_range"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.kind} [{self.state}] {self.id}"

    @property
    def is_finished(self) -> bool:
        return self.state in self.FINISHED_STATES


class EffectLedger(models.Model):
    """One row per completed step with an effect (§3.5).

    Written in the same transaction as the effect, so a retry after a crash
    skips exactly the steps that committed and repeats exactly the ones that
    did not.
    """

    task = models.ForeignKey(TaskRun, on_delete=models.CASCADE, related_name="effects")
    step = models.CharField(max_length=100)
    result = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task", "step"], name="one_effect_per_task_step")]

    def __str__(self) -> str:
        return f"{self.task_id}:{self.step}"
