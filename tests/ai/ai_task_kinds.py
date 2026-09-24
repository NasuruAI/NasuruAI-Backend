"""Throwaway task kinds for the taskq tests.

Effects are AuditLog rows labelled with the task's payload, so a test can count
exactly how many times an effect really committed.
"""

from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.core.models import AuditLog
from apps.taskq.errors import PermanentTaskError, Waiting
from apps.taskq.registry import task


def effect(label: str) -> dict:
    AuditLog.objects.create(action=AuditLog.Action.CREATE, target_label=label)
    return {"label": label}


def effects(label: str) -> int:
    return AuditLog.objects.filter(target_label=label).count()


@task("test.effect", max_attempts=3)
def one_effect(ctx):
    ctx.step("write", lambda: effect(ctx.payload["label"]))
    return {"label": ctx.payload["label"]}


@task("test.three_steps", max_attempts=5)
def three_steps(ctx):
    label = ctx.payload["label"]
    for name in ("a", "b", "c"):
        ctx.step(name, lambda name=name: effect(f"{label}:{name}"))
    return {"steps": 3}


@task("test.always_fails", max_attempts=3, backoff_base=0.01, backoff_cap=0.01)
def always_fails(ctx):
    raise RuntimeError("boom")


@task("test.permanent")
def permanent(ctx):
    raise PermanentTaskError("cannot ever work")


@task("test.llm_permanent")
def llm_permanent(ctx):
    raise LlmPermanentError("bad request")


@task("test.llm_transient", max_attempts=5)
def llm_transient(ctx):
    raise LlmTransientError("rate limited", retry_after=100)


@task("test.waits")
def waits(ctx):
    raise Waiting(30, "extraction in flight")


@task("test.heartbeat")
def heartbeat(ctx):
    ctx.heartbeat()
    return {"beat": True}


@task("test.ingest", queue="ingest")
def ingest(ctx):
    return None


@task("test.progress")
def progress(ctx):
    ctx.set_progress(step="reading", done=1)
    ctx.set_progress(done=2)
    return {"ok": True}
