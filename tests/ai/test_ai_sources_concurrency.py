"""Freshness races: two researchers, two checks, one source."""

from collections import Counter
from datetime import timedelta

import pytest
from django.utils import timezone

from apps.sources import services
from apps.sources.models import Fact, FreshnessLog, ReviewItem, Source

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def test_two_researchers_resolving_at_once_resolve_once(make_staff, run_concurrently):
    people = [make_staff(f"r{i}@nasuru.com", can_research=True) for i in range(5)]
    source = Source.objects.create(name="S", url="https://x.gov/a")
    Fact.objects.create(
        source=source, key="k", label="k", value=1, verified_at=timezone.now() - timedelta(days=60)
    )
    item = ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)

    def resolve(i):
        try:
            services.resolve(item.pk, user=people[i], resolution="no_change_needed", note=f"checked by {i}")
            return "resolved"
        except services.ReviewConflict:
            return "conflict"

    results, errors = run_concurrently(resolve, 5)
    assert errors == [None] * 5
    assert Counter(results) == {"resolved": 1, "conflict": 4}
    assert FreshnessLog.objects.filter(action=FreshnessLog.Action.RESEARCHER_VERIFIED).count() == 1


def test_concurrent_change_detections_keep_one_open_item(run_concurrently):
    source = Source.objects.create(
        name="S", url="https://x.gov/b", content_hash="h0", normalized_text="Salary 41,700", status="ok"
    )

    def detect(i):
        return services.record_fetch(source.pk, text=f"Salary {43000 + i}", content_hash=f"h{i + 1}")

    results, errors = run_concurrently(detect, 6)
    assert errors == [None] * 6
    assert ReviewItem.objects.filter(source=source, status="open").count() == 1
    item = ReviewItem.objects.get()
    assert "-Salary 41,700" in item.diff  # always diffed from what was last reviewed
