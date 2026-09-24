"""Two polls of one feed at once never duplicate a posting."""

import pytest
from django.utils import timezone

from apps.ingestion import services
from apps.ingestion.models import Feed, RawPosting
from apps.ingestion.normalize import Posting

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def test_concurrent_stores_of_one_feed_keep_one_row_per_posting(run_concurrently):
    feed = Feed.objects.create(provider="greenhouse", identifier="acme")
    postings = [
        Posting(external_id=str(i), title=f"Job {i}", company="Acme", posted_at=timezone.now())
        for i in range(20)
    ]

    results, errors = run_concurrently(lambda i: services.store_postings(feed.pk, postings), 4)
    assert errors == [None] * 4
    assert RawPosting.objects.filter(feed=feed).count() == 20
    assert sum(r["created"] for r in results) == 20
