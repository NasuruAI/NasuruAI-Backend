"""Task kinds for notifications."""

from apps.taskq.registry import task

from . import services


@task("notify.send", queue="notify", max_attempts=3, lease_seconds=60, priority=3)
def send(ctx):
    """Send one ledger row. Retries live in the ledger (``not_before``), not
    here: the claim makes a second run of this task harmless."""
    return {"outcome": services.send(ctx.payload["delivery_id"])}
