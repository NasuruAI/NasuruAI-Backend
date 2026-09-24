"""Built-in task kinds."""

from django.utils import timezone

from .registry import task


@task("taskq.ping", queue="interactive", max_attempts=1, priority=0)
def ping(ctx):
    """End-to-end health check: enqueue → relay/broker → worker → ledger.

    ``make taskq-ping`` enqueues one and waits for a worker to answer it.
    """
    return {"pong": True, "at": timezone.now().isoformat(), "attempt": ctx.attempts}
