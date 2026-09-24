"""Exceptions that tell the worker what happened to a task.

A handler signals its outcome by returning (success) or raising one of these.
Anything else it raises is treated as transient and retried until the task's
attempt budget runs out (docs/nasuru-ai/job-queue.md §3.6).
"""


class TaskqError(Exception):
    """Base class."""


class UnknownTaskKind(TaskqError):
    """No handler is registered for this kind."""


class LeaseLost(TaskqError):
    """Another worker owns this task now. Stop immediately and write nothing."""


class Cancelled(TaskqError):
    """Somebody cancelled the task while it was running."""


class Waiting(TaskqError):
    """Not an error: come back later without spending an attempt.

    Used when a task depends on other work in flight (an answer pack waiting for
    the one shared form extraction) or on a rate-limit token.
    """

    def __init__(self, seconds: float, reason: str = ""):
        super().__init__(reason or f"waiting {seconds}s")
        self.seconds = max(0.5, float(seconds))
        self.reason = reason


class PermanentTaskError(TaskqError):
    """Retrying cannot help. The task goes straight to ``dead``."""


class TransientTaskError(TaskqError):
    """Retry with backoff; honour ``retry_after`` when the caller knows it."""

    def __init__(self, message: str = "", retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after
