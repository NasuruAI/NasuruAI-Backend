"""Reports arriving together: a job is hidden exactly once, and one person's
double-tap is one report."""

import pytest
from django.contrib.auth import get_user_model
from jobs_support import make_feed, make_posting

from apps.jobs import scams, services
from apps.jobs.models import Job, ScamReport

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]
User = get_user_model()


@pytest.fixture
def job():
    services.process_postings([make_posting(make_feed()).pk])
    return Job.objects.get()


def test_simultaneous_reports_from_different_people_hide_the_job_once(run_concurrently, job):
    users = [User.objects.create_user(email=f"r{i}@example.com", password="pass-word-1234") for i in range(5)]
    results, errors = run_concurrently(lambda i: scams.report_job(users[i], job), 5)
    assert errors == [None] * 5
    assert all(created for _, created in results)
    job.refresh_from_db()
    assert job.hidden_by_moderator and job.moderation_note == scams.AUTO_HIDE_NOTE
    assert ScamReport.objects.filter(job=job).count() == 5


def test_one_person_reporting_at_once_is_one_report(run_concurrently, job):
    user = User.objects.create_user(email="r@example.com", password="pass-word-1234")
    results, errors = run_concurrently(lambda i: scams.report_job(user, job), 4)
    assert errors == [None] * 4
    assert sum(created for _, created in results) == 1
    assert ScamReport.objects.count() == 1
