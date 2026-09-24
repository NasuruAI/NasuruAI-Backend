"""US-204 races: a double-fired daily pass still sends one digest."""

import uuid
from datetime import date

import pytest
from django.db import connection
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.jobs import alerts
from apps.jobs.models import Employer, Job, JobAlertSent
from apps.jobs.normalize import normalize_title
from apps.notify.models import Category, Delivery

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def test_two_passes_at_once_send_one_digest(ai_user, run_concurrently):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate, "work", {"title": "Data Analyst", "employer": "Bank", "skills": []}
    )
    for skill in ("SQL", "Python", "Tableau"):
        candidate_services.add_fact(candidate, "skill", {"name": skill})
    employer = Employer.objects.create(name="Acme", normalized_name="acme", country="GB")
    now = timezone.now()
    Job.objects.create(
        canonical_key=uuid.uuid4().hex,
        employer=employer,
        title="Data Analyst",
        normalized_title=normalize_title("Data Analyst"),
        country="GB",
        description_text="SQL, Python and Tableau.",
        first_seen_at=now,
        last_seen_at=now,
        visible=True,
        trust_score=80,
    )
    alerts.settings_for(candidate)
    connection.close()

    results, errors = run_concurrently(lambda i: alerts.digest(candidate, date(2026, 9, 24)), 4)
    assert errors == [None] * 4
    assert sorted(results) == [0, 0, 0, 1]
    assert JobAlertSent.objects.count() == 1
    keys = set(Delivery.objects.filter(category=Category.JOB_ALERT).values_list("dedupe_key", flat=True))
    assert len(keys) == 1
