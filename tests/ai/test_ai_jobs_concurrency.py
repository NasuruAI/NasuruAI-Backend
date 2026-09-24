"""Overlapping polls never duplicate a job or deadlock; racing verifications keep one row per check."""

import pytest
from jobs_support import make_feed, make_posting

from apps.jobs import services
from apps.jobs.models import Employer, Job, JobCheck, JobSource

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def test_overlapping_polls_make_one_job_per_role(run_concurrently):
    feeds = [make_feed("greenhouse", "acme"), make_feed("adzuna", "gb", params={"what": "x"})]
    batches = [
        [
            make_posting(feed, str(i), title=f"Role {i}", company="Acme Ltd" if n else "ACME LIMITED").pk
            for i in range(15)
        ]
        for n, feed in enumerate(feeds)
    ]
    # Opposite orders give the best chance of a lock-order deadlock, if one exists.
    batches = [batches[0], list(reversed(batches[1])), batches[0], list(reversed(batches[1]))]

    _, errors = run_concurrently(lambda i: services.process_postings(batches[i]), 4)
    assert errors == [None] * 4
    assert Employer.objects.count() == 1
    assert Job.objects.count() == 15
    assert JobSource.objects.count() == 30


def test_racing_verifications_keep_one_result_per_check(run_concurrently):
    services.process_postings([make_posting(make_feed()).pk])
    job = Job.objects.get()

    _, errors = run_concurrently(lambda i: services.store_checks(job.pk), 4)
    assert errors == [None] * 4
    assert JobCheck.objects.filter(job=job).count() == 5
