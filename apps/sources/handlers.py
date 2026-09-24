"""Task kinds for the change-watch."""

from apps.taskq.registry import task

from . import fetch, services
from .models import Source


@task("sources.check", queue="ingest", max_attempts=4, lease_seconds=120, priority=6)
def check_source(ctx):
    """Fetch one source and record what changed.

    The network call happens outside any transaction; only the recording step
    is fenced, so a retry after a crash never records the same fetch twice.

    A failed fetch is retried within the task, and counted against the source
    only once, when the last attempt fails. "Three failures before a review"
    therefore means three failed daily checks, not one bad afternoon.
    """
    source = Source.objects.filter(pk=ctx.payload["source_id"], is_active=True).first()
    if source is None:
        return {"outcome": "inactive"}

    try:
        fetched = fetch.fetch(source.url, etag=source.etag, last_modified=source.last_modified_header)
    except fetch.FetchBlocked as exc:
        reason = str(exc)
        outcome = ctx.step("record", lambda: services.record_failure(source.pk, reason, blocked=True))
        return {"outcome": outcome}
    except fetch.FetchFailed as exc:
        if not ctx.is_last_attempt:
            raise
        # Recorded as an outcome, not a dead task: a government site being
        # down is the change-watch working, not a bug to replay.
        reason = str(exc)
        outcome = ctx.step("record", lambda: services.record_failure(source.pk, reason))
        return {"outcome": outcome}

    if fetched.not_modified:
        outcome = ctx.step("record", lambda: services.record_not_modified(source.pk))
    else:
        outcome = ctx.step(
            "record",
            lambda: services.record_fetch(
                source.pk,
                text=fetched.text,
                content_hash=fetched.hash,
                etag=fetched.etag,
                last_modified=fetched.last_modified,
            ),
        )
    return {"outcome": outcome}
