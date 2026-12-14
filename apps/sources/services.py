"""The freshness workflow (docs/nasuru-ai/architecture.md §10; ui/staff-console.md §3).

Daily: fetch each watched source. Then one of four things happens:

* **First fetch** — record the baseline. Nothing is verified by a machine that
  has never been checked by a person.
* **Unchanged** — the facts citing the source are re-verified automatically,
  *unless* a detected change is still waiting for review. An unreviewed change
  must never be papered over by the next day's identical fetch.
* **Changed** — open (or refresh) a review item with a diff against the content
  as last reviewed. Facts are not touched, so they go stale on schedule and
  stop producing "Eligible" until a researcher acts.
* **Failing / blocked** — after repeated failures, a review item asks a person.
"""

from __future__ import annotations

import difflib
import logging
from datetime import timedelta

from django.apps import apps
from django.db import transaction
from django.db.models import Count, Q
from django.utils import timezone

from apps.core import audit
from apps.taskq import api as taskq

from .models import FreshnessLog, ReviewItem, Source, SourcedModel
from .normalize import is_suspect_content

logger = logging.getLogger(__name__)

FAILURES_BEFORE_REVIEW = 3
MAX_DIFF_LINES = 400


class ReviewConflict(Exception):
    """The item was resolved by someone else first."""


# ---------------------------------------------------------------------------
# Provenance across every sourced model
# ---------------------------------------------------------------------------


def sourced_models() -> list[type[SourcedModel]]:
    return [model for model in apps.get_models() if issubclass(model, SourcedModel)]


def reverify_facts(source: Source, when=None) -> int:
    """Mark every fact citing ``source`` as verified now. Returns the count."""
    when = when or timezone.now()
    recheck_after = when + timedelta(days=source.freshness_days)
    return sum(
        model.objects.filter(source=source).update(verified_at=when, recheck_after=recheck_after)
        for model in sourced_models()
    )


def facts_citing(source: Source) -> int:
    return sum(model.objects.filter(source=source).count() for model in sourced_models())


def unified_diff(old: str, new: str) -> str:
    lines = list(
        difflib.unified_diff(
            old.splitlines(), new.splitlines(), "as last reviewed", "as fetched now", lineterm="", n=2
        )
    )
    if len(lines) > MAX_DIFF_LINES:
        lines = [*lines[:MAX_DIFF_LINES], f"… {len(lines) - MAX_DIFF_LINES} more diff lines not shown"]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Recording fetch outcomes
# ---------------------------------------------------------------------------


def has_open_change(source: Source) -> bool:
    return source.review_items.filter(
        status=ReviewItem.Status.OPEN, kind=ReviewItem.Kind.CONTENT_CHANGED
    ).exists()


@transaction.atomic
def record_fetch(source_id, *, text: str, content_hash: str, etag: str = "", last_modified: str = "") -> str:
    """Record a successful fetch. Returns baseline | unchanged | changed | blocked."""
    source = Source.objects.select_for_update().get(pk=source_id)
    if is_suspect_content(text):
        # A 200 whose body has no usable content — a WAF challenge or an empty
        # page. Never store it (it would poison the grounded Q&A) or overwrite
        # good content; count it as blocked so a researcher is asked.
        return record_failure(
            source_id,
            "Fetched page was a bot-protection or empty page, not the real document.",
            blocked=True,
        )
    now = timezone.now()
    source.last_fetched_at = now
    source.consecutive_failures = 0
    source.last_error = ""
    source.etag = etag or source.etag
    source.last_modified_header = last_modified or source.last_modified_header
    _close_failure_items(source)

    if not source.content_hash:
        source.content_hash = content_hash
        source.normalized_text = text
        source.status = Source.Status.OK
        source.save()
        FreshnessLog.objects.create(source=source, action=FreshnessLog.Action.BASELINE)
        return "baseline"

    if content_hash == source.content_hash:
        return _record_unchanged(source, now)

    return _record_changed(source, text, content_hash, now)


def record_not_modified(source_id) -> str:
    """The server answered 304: identical to an unchanged fetch."""
    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=source_id)
        now = timezone.now()
        source.last_fetched_at = now
        source.consecutive_failures = 0
        source.last_error = ""
        _close_failure_items(source)
        if not source.content_hash:
            source.save()
            return "baseline_pending"
        return _record_unchanged(source, now)


def _record_unchanged(source: Source, now) -> str:
    if has_open_change(source):
        # Still the changed content nobody has reviewed. Keep facts ageing.
        source.status = Source.Status.CHANGED
        source.save()
        return "unchanged_pending_review"
    reverified = reverify_facts(source, now) if source.last_verified_at else 0
    if source.last_verified_at:
        source.last_verified_at = now
    source.status = Source.Status.OK
    source.save()
    FreshnessLog.objects.create(
        source=source, action=FreshnessLog.Action.UNCHANGED, facts_reverified=reverified
    )
    return "unchanged"


def _record_changed(source: Source, text: str, content_hash: str, now) -> str:
    item = (
        source.review_items.select_for_update()
        .filter(status=ReviewItem.Status.OPEN, kind=ReviewItem.Kind.CONTENT_CHANGED)
        .first()
    )
    if item is None:
        item = ReviewItem(
            source=source,
            kind=ReviewItem.Kind.CONTENT_CHANGED,
            baseline_text=source.normalized_text,
            old_hash=source.content_hash,
            detected_at=now,
        )
    item.new_hash = content_hash
    item.diff = unified_diff(item.baseline_text, text)
    item.detail = f"{facts_citing(source)} facts cite this source."
    item.save()

    source.content_hash = content_hash
    source.normalized_text = text
    source.last_changed_at = now
    source.status = Source.Status.CHANGED
    source.save()
    FreshnessLog.objects.create(source=source, action=FreshnessLog.Action.CHANGE_DETECTED)
    return "changed"


@transaction.atomic
def record_failure(source_id, error: str, *, blocked: bool = False) -> str:
    source = Source.objects.select_for_update().get(pk=source_id)
    source.last_fetched_at = timezone.now()
    source.consecutive_failures += 1
    source.last_error = error[:500]
    source.status = Source.Status.BLOCKED if blocked else Source.Status.FAILING
    source.save()

    if blocked or source.consecutive_failures >= FAILURES_BEFORE_REVIEW:
        kind = ReviewItem.Kind.ROBOTS_BLOCKED if blocked else ReviewItem.Kind.FETCH_FAILING
        item = source.review_items.filter(status=ReviewItem.Status.OPEN, kind=kind).first()
        if item is None:
            ReviewItem.objects.create(source=source, kind=kind, detail=error[:500])
        else:
            item.detail = error[:500]
            item.save(update_fields=["detail", "updated_at"])
    return source.status


def _close_failure_items(source: Source) -> None:
    """A successful fetch resolves any open failure items by itself."""
    source.review_items.filter(
        status=ReviewItem.Status.OPEN,
        kind__in=[ReviewItem.Kind.FETCH_FAILING, ReviewItem.Kind.ROBOTS_BLOCKED],
    ).update(
        status=ReviewItem.Status.DISMISSED,
        resolved_at=timezone.now(),
        resolution_note="Resolved automatically: the source fetched successfully.",
    )


# ---------------------------------------------------------------------------
# Researcher actions
# ---------------------------------------------------------------------------


def resolve(item_id, *, user, resolution: str, note: str) -> ReviewItem:
    """Close a review item. ``note`` is required: the log must say why.

    Raises :class:`ReviewConflict` if another researcher got there first — the
    conditional UPDATE is the lock, so two people clicking at once can't both
    re-verify the facts.
    """
    if resolution not in (
        ReviewItem.Status.NO_CHANGE_NEEDED,
        ReviewItem.Status.CHANGE_DRAFTED,
        ReviewItem.Status.DISMISSED,
    ):
        raise ValueError(f"Unknown resolution {resolution!r}")
    note = (note or "").strip()
    if not note:
        raise ValueError("A resolution note is required.")

    with transaction.atomic():
        now = timezone.now()
        claimed = ReviewItem.objects.filter(pk=item_id, status=ReviewItem.Status.OPEN).update(
            status=resolution, resolved_by=user, resolved_at=now, resolution_note=note, updated_at=now
        )
        if not claimed:
            raise ReviewConflict(str(item_id))
        item = ReviewItem.objects.select_related("source").get(pk=item_id)
        source = Source.objects.select_for_update().get(pk=item.source_id)

        reverified = 0
        if resolution == ReviewItem.Status.NO_CHANGE_NEEDED and item.kind == ReviewItem.Kind.CONTENT_CHANGED:
            # The researcher read the diff and nothing we show is affected. The
            # new content becomes the baseline and the facts are verified.
            reverified = reverify_facts(source, now)
            source.last_verified_at = now
            source.status = Source.Status.OK
            source.save()
            FreshnessLog.objects.create(
                source=source,
                action=FreshnessLog.Action.RESEARCHER_VERIFIED,
                actor=user,
                facts_reverified=reverified,
                note=note,
            )
        elif resolution == ReviewItem.Status.CHANGE_DRAFTED:
            # Facts stay as they are and age out; the rule change replaces them.
            source.status = Source.Status.OK
            source.save()

        audit.record(
            "update",
            target=item,
            actor=user,
            target_label=f"Review: {source.name}",
            metadata={"resolution": resolution, "facts_reverified": reverified, "note": note[:500]},
        )
    return item


def verify_source(source_id, *, user, note: str) -> int:
    """A researcher confirms a source by hand (first verification, or a check
    outside the change-watch). Returns the number of facts re-verified."""
    note = (note or "").strip()
    if not note:
        raise ValueError("A verification note is required.")
    with transaction.atomic():
        source = Source.objects.select_for_update().get(pk=source_id)
        if has_open_change(source):
            raise ReviewConflict("Resolve the open change review for this source first.")
        now = timezone.now()
        reverified = reverify_facts(source, now)
        source.last_verified_at = now
        source.save(update_fields=["last_verified_at", "updated_at"])
        FreshnessLog.objects.create(
            source=source,
            action=FreshnessLog.Action.RESEARCHER_VERIFIED,
            actor=user,
            facts_reverified=reverified,
            note=note,
        )
        audit.record("update", target=source, actor=user, metadata={"verified": True, "note": note[:500]})
    return reverified


# ---------------------------------------------------------------------------
# Scheduling and reporting
# ---------------------------------------------------------------------------


def due_sources():
    now = timezone.now()
    watched = Source.objects.filter(is_active=True, watch=True)
    due_ids = []
    for source_id, last, hours in watched.values_list("pk", "last_fetched_at", "watch_interval_hours"):
        if last is None or last + timedelta(hours=hours) <= now:
            due_ids.append(source_id)
    return Source.objects.filter(pk__in=due_ids)


def schedule_due_checks() -> int:
    """Enqueue a check for every source that is due. Single-flight per source,
    so an overlapping scheduler run never double-fetches a page."""
    count = 0
    with transaction.atomic():
        for source_id in due_sources().values_list("pk", flat=True):
            enqueued = taskq.enqueue(
                "sources.check",
                {"source_id": str(source_id)},
                singleflight_key=f"sources.check:{source_id}",
                subject=f"source:{source_id}",
            )
            count += int(enqueued.created)
    return count


def schedule_discovery() -> int:
    """Enqueue a reference-page discovery run for every active route that has a
    guide. Single-flight per route, so overlapping scheduler runs never follow
    the same guide twice at once. Returns how many were enqueued."""
    Route = apps.get_model("rules", "Route")
    count = 0
    with transaction.atomic():
        route_ids = Route.objects.filter(is_active=True, guide_source__isnull=False).values_list(
            "pk", flat=True
        )
        for route_id in route_ids:
            enqueued = taskq.enqueue(
                "sources.discover",
                {"route_id": str(route_id)},
                singleflight_key=f"sources.discover:{route_id}",
                subject=f"route:{route_id}",
            )
            count += int(enqueued.created)
    return count


def freshness_report(country: str | None = None) -> list[dict]:
    """Per-country freshness: what the dashboard and the public trust page show."""
    now = timezone.now()
    rows: dict[str, dict] = {}

    def bucket(code: str) -> dict:
        return rows.setdefault(
            code or "INTL",
            {
                "country": code or "INTL",
                "facts": 0,
                "fresh": 0,
                "stale": 0,
                "sources": 0,
                "sources_failing": 0,
                "reviews_open": 0,
                "reviews_overdue": 0,
            },
        )

    sources = Source.objects.filter(is_active=True)
    if country:
        sources = sources.filter(country=country)
    for code, total, failing in (
        sources.values_list("country")
        .annotate(total=Count("pk"), failing=Count("pk", filter=Q(status__in=["failing", "blocked"])))
        .values_list("country", "total", "failing")
    ):
        entry = bucket(code)
        entry["sources"] += total
        entry["sources_failing"] += failing

    for model in sourced_models():
        qs = model.objects.filter(source__is_active=True)
        if country:
            qs = qs.filter(source__country=country)
        for code, total, stale in (
            qs.values_list("source__country")
            .annotate(total=Count("pk"), stale=Count("pk", filter=Q(recheck_after__lt=now)))
            .values_list("source__country", "total", "stale")
        ):
            entry = bucket(code)
            entry["facts"] += total
            entry["stale"] += stale
            entry["fresh"] += total - stale

    reviews = ReviewItem.objects.filter(status=ReviewItem.Status.OPEN, source__is_active=True)
    if country:
        reviews = reviews.filter(source__country=country)
    for code, total, overdue in (
        reviews.values_list("source__country")
        .annotate(total=Count("pk"), overdue=Count("pk", filter=Q(due_at__lt=now)))
        .values_list("source__country", "total", "overdue")
    ):
        entry = bucket(code)
        entry["reviews_open"] += total
        entry["reviews_overdue"] += overdue

    for entry in rows.values():
        entry["fresh_percent"] = round(100 * entry["fresh"] / entry["facts"], 1) if entry["facts"] else None
    return sorted(rows.values(), key=lambda entry: entry["country"])
