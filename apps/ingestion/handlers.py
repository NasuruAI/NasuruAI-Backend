"""Task kinds for ingestion."""

import time

from apps.taskq.registry import task

from . import http, services
from .adapters import ADAPTERS
from .models import Feed


@task("ingestion.poll_feed", queue="ingest", max_attempts=4, lease_seconds=300, priority=6)
def poll_feed(ctx):
    """Fetch one feed and store what changed.

    The fetch happens outside any transaction; storing is one fenced step, so a
    retry after a crash never double-counts a poll. A missing board is a
    permanent outcome (recorded, not retried); a flaky source retries and is
    recorded as failing only when the last attempt fails.
    """
    feed = Feed.objects.filter(pk=ctx.payload["feed_id"], is_active=True).first()
    if feed is None:
        return {"outcome": "inactive"}
    started = time.monotonic()
    try:
        postings, dropped = ADAPTERS[feed.provider](feed)
    except http.NotFound as exc:
        reason = str(exc)
        return {
            "outcome": ctx.step("record", lambda: services.record_failure(feed.pk, reason, not_found=True))
        }
    except http.SourceFailed as exc:
        if not ctx.is_last_attempt:
            raise
        reason = str(exc)
        return {"outcome": ctx.step("record", lambda: services.record_failure(feed.pk, reason))}
    duration_ms = int((time.monotonic() - started) * 1000)
    return ctx.step("store", lambda: services.store_postings(feed.pk, postings, dropped, duration_ms))
