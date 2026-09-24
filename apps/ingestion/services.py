"""Storing polls, recording failures, scheduling."""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from apps.taskq import api as taskq

from .models import Feed, IngestionRun, RawPosting
from .normalize import Posting
from .signals import postings_changed

#: A search result not seen for this long is treated as closed.
SEARCH_RESULT_TTL = timedelta(days=14)
#: A board that 404s this many polls running is switched off for a person to check.
NOT_FOUND_LIMIT = 3


def _fields(posting: Posting) -> dict:
    return {
        "title": posting.title,
        "company": posting.company,
        "location_text": posting.location_text,
        "countries": posting.countries,
        "remote": posting.remote,
        "employment_type": posting.employment_type,
        "department": posting.department,
        "description_html": posting.description_html,
        "description_text": posting.description_text,
        "apply_url": posting.apply_url[:1000],
        "listing_url": posting.listing_url[:1000],
        "posted_at": posting.posted_at,
        "salary_min": posting.salary_min,
        "salary_max": posting.salary_max,
        "salary_currency": posting.salary_currency,
        "salary_period": posting.salary_period,
        "salary_is_estimate": posting.salary_is_estimate,
    }


def store_postings(feed_id, postings: list[Posting], dropped: int = 0, duration_ms: int = 0) -> dict:
    now = timezone.now()
    created: list = []
    updated: list = []
    with transaction.atomic():
        feed = Feed.objects.select_for_update().get(pk=feed_id)
        existing = {row.external_id: row for row in RawPosting.objects.select_for_update().filter(feed=feed)}
        seen: set[str] = set()
        for posting in postings:
            if posting.external_id in seen:
                continue  # a provider listing the same job twice in one response
            seen.add(posting.external_id)
            digest = posting.content_hash()
            row = existing.get(posting.external_id)
            if row is None:
                row = RawPosting.objects.create(
                    feed=feed,
                    external_id=posting.external_id,
                    content_hash=digest,
                    first_seen_at=now,
                    last_seen_at=now,
                    **_fields(posting),
                )
                created.append(row.pk)
                continue
            changes: dict[str, object] = {"last_seen_at": now}
            if row.closed_at is not None or row.content_hash != digest:
                changes.update(_fields(posting), content_hash=digest, closed_at=None)
                updated.append(row.pk)
            RawPosting.objects.filter(pk=row.pk).update(updated_at=now, **changes)

        open_rows = RawPosting.objects.filter(feed=feed, closed_at__isnull=True).exclude(external_id__in=seen)
        if feed.provider not in Feed.COMPLETE_LISTING:
            open_rows = open_rows.filter(last_seen_at__lt=now - SEARCH_RESULT_TTL)
        closed = list(open_rows.values_list("pk", flat=True))
        RawPosting.objects.filter(pk__in=closed).update(closed_at=now, updated_at=now)

        feed.status = Feed.Status.OK
        feed.last_polled_at = now
        feed.consecutive_failures = 0
        feed.last_error = ""
        feed.open_postings = RawPosting.objects.filter(feed=feed, closed_at__isnull=True).count()
        feed.save()
        IngestionRun.objects.create(
            feed=feed,
            status=IngestionRun.Status.OK,
            fetched=len(postings),
            created_count=len(created),
            updated_count=len(updated),
            closed_count=len(closed),
            dropped=dropped,
            duration_ms=duration_ms,
        )
        transaction.on_commit(
            lambda: postings_changed.send(
                sender=Feed, feed_id=feed_id, created=created, updated=updated, closed=closed
            )
        )
    return {
        "fetched": len(postings),
        "created": len(created),
        "updated": len(updated),
        "closed": len(closed),
        "dropped": dropped,
    }


def record_failure(feed_id, error: str, *, not_found: bool = False) -> str:
    with transaction.atomic():
        feed = Feed.objects.select_for_update().get(pk=feed_id)
        feed.consecutive_failures += 1
        feed.last_error = error[:500]
        feed.last_polled_at = timezone.now()
        feed.status = Feed.Status.NOT_FOUND if not_found else Feed.Status.FAILING
        if not_found and feed.consecutive_failures >= NOT_FOUND_LIMIT:
            feed.is_active = False  # the board moved or closed: a person checks it
        feed.save()
        IngestionRun.objects.create(feed=feed, status=IngestionRun.Status.FAILED, error=error[:500])
    return feed.status


def due_feeds():
    now = timezone.now()
    ids = [
        feed_id
        for feed_id, last, hours in Feed.objects.filter(is_active=True).values_list(
            "pk", "last_polled_at", "poll_interval_hours"
        )
        if last is None or last + timedelta(hours=hours) <= now
    ]
    return Feed.objects.filter(pk__in=ids)


def enqueue_poll(feed, *, owner=None, priority: int | None = None):
    return taskq.enqueue(
        "ingestion.poll_feed",
        {"feed_id": str(feed.pk)},
        singleflight_key=f"ingestion.poll:{feed.pk}",
        owner=owner,
        subject=f"feed:{feed.pk}",
        priority=priority,
    )


def schedule_due_polls() -> int:
    count = 0
    with transaction.atomic():
        for feed in due_feeds():
            count += int(enqueue_poll(feed).created)
    return count
