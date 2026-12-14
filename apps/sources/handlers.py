"""Task kinds for the change-watch."""

from apps.taskq.registry import task

from . import discovery, fetch, services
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


@task("sources.discover", queue="ingest", max_attempts=3, lease_seconds=120, priority=4)
def discover_references(ctx):
    """Follow one route guide's links out to its official detail pages and add
    the on-topic ones to the route's Q&A corpus (fully automatic).

    The guide is fetched fresh — no conditional GET — because we need its links,
    not just whether it changed. A guide behind a WAF that we cannot read today
    is reported as an outcome, not a dead task: discovery is best-effort and the
    daily run tries again tomorrow.
    """
    from apps.rules.models import Route

    route = (
        Route.objects.filter(pk=ctx.payload["route_id"], is_active=True)
        .select_related("guide_source")
        .first()
    )
    guide = route.guide_source if route is not None else None
    if route is None or guide is None:
        return {"outcome": "no_guide"}

    try:
        fetched = fetch.fetch(guide.url)
    except fetch.FetchBlocked as exc:
        return {"outcome": "blocked", "detail": str(exc)[:200]}
    except fetch.FetchFailed as exc:
        if not ctx.is_last_attempt:
            raise
        return {"outcome": "fetch_failed", "detail": str(exc)[:200]}

    result = ctx.step("absorb", lambda: discovery.absorb(route, guide, fetched.links))
    return {"outcome": "ok", **result}
