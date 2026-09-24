"""Task kinds and their policies.

Each app declares its kinds in ``<app>/handlers.py``::

    from apps.taskq.registry import task

    @task("rules.recompute_candidate", queue="interactive", priority=2)
    def recompute_candidate(ctx):
        ...

The spec (queue, attempts, lease, backoff) lives with the handler, so a call site
only ever says *what* to run, never *how*.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from .errors import UnknownTaskKind

QUEUES = ("interactive", "llm", "browser", "ingest", "notify", "maintenance")


@dataclass(frozen=True)
class TaskSpec:
    kind: str
    handler: Callable
    queue: str = "interactive"
    max_attempts: int = 5
    lease_seconds: int = 60
    priority: int = 5
    backoff_base: float = 2.0
    backoff_cap: float = 600.0


_registry: dict[str, TaskSpec] = {}


def task(
    kind: str,
    *,
    queue: str = "interactive",
    max_attempts: int = 5,
    lease_seconds: int = 60,
    priority: int = 5,
    backoff_base: float = 2.0,
    backoff_cap: float = 600.0,
):
    if queue not in QUEUES:
        raise ValueError(f"Unknown queue {queue!r}; expected one of {QUEUES}.")
    if not 0 <= priority <= 9:
        raise ValueError("priority must be between 0 and 9")
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    def decorator(fn: Callable) -> Callable:
        existing = _registry.get(kind)
        if existing is not None and existing.handler is not fn:
            # Two handlers for one kind would make behaviour depend on import
            # order. Re-registering the same function (module reload) is fine.
            if getattr(existing.handler, "__qualname__", None) != getattr(fn, "__qualname__", None):
                raise ValueError(f"Task kind {kind!r} is already registered.")
        _registry[kind] = TaskSpec(
            kind=kind,
            handler=fn,
            queue=queue,
            max_attempts=max_attempts,
            lease_seconds=lease_seconds,
            priority=priority,
            backoff_base=backoff_base,
            backoff_cap=backoff_cap,
        )
        return fn

    return decorator


def get(kind: str) -> TaskSpec:
    try:
        return _registry[kind]
    except KeyError:
        raise UnknownTaskKind(f"No handler registered for task kind {kind!r}.") from None


def kinds() -> list[str]:
    return sorted(_registry)


def unregister(kind: str) -> None:
    """For tests that register throwaway kinds."""
    _registry.pop(kind, None)
