"""Two devices moving one card at once: exactly one move lands; the other gets
a conflict with the current card."""

import pytest
from django.contrib.auth import get_user_model
from jobs_support import make_feed, make_posting

from apps.accounts.models import StudentProfile
from apps.candidates import services as candidate_services
from apps.jobs import services as job_services
from apps.jobs.models import Job
from apps.tracking import services
from apps.tracking.models import Application, Event

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def test_racing_moves_one_wins(run_concurrently):
    user = get_user_model().objects.create_user(email="t@example.com", password="pass-word-1234")
    StudentProfile.objects.get_or_create(user=user)
    candidate = candidate_services.get_or_create_candidate(user)
    job_services.process_postings([make_posting(make_feed()).pk])
    app, _ = services.create_card(candidate, job=Job.objects.get())
    targets = ["applied", "withdrawn", "pack_ready", "applied"]

    results, errors = run_concurrently(lambda i: services.move(candidate, app.pk, targets[i], 1), 4)
    assert sum(error is None for error in errors) == 1
    assert all(isinstance(error, services.Conflict) for error in errors if error is not None)
    app = Application.objects.get(pk=app.pk)
    assert app.version == 2 and Event.objects.filter(application=app).count() == 2
