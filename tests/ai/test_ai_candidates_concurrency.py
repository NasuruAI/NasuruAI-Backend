"""Profile races: two devices, double-taps, and bursts of edits."""

from collections import Counter

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction

from apps.candidates import services
from apps.candidates.models import Candidate, CandidateDocument, DestinationChoice

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def candidate(ai_user):
    return services.get_or_create_candidate(ai_user)


def test_two_devices_confirming_one_fact_confirm_it_once(candidate, run_concurrently):
    fact = services.add_fact(candidate, "skill", {"name": "SQL"})

    def edit(i):
        try:
            with transaction.atomic():
                services.edit_fact(candidate, fact.pk, fact.version, {"name": f"device-{i}"})
            return "saved"
        except services.VersionConflict:
            return "conflict"

    results, errors = run_concurrently(edit, 6)
    assert errors == [None] * 6
    assert Counter(results) == {"saved": 1, "conflict": 5}
    fact.refresh_from_db()
    assert fact.version == 2


def test_racing_destination_choices_leave_exactly_one_active(candidate, run_concurrently):
    countries = ["DE", "GB", "CA", "IE", "NL", "CH"]

    def choose(i):
        with transaction.atomic():
            return services.choose_destination(candidate, countries[i]).country

    results, errors = run_concurrently(choose, 6)
    assert errors == [None] * 6
    assert DestinationChoice.objects.filter(candidate=candidate, active=True).count() == 1


def test_the_same_file_uploaded_from_two_tabs_is_one_document(candidate, run_concurrently):
    def upload(i):
        with transaction.atomic():
            file = SimpleUploadedFile("cv.pdf", b"%PDF-1.4 same bytes", content_type="application/pdf")
            return services.add_document(candidate, file, "cv").document.pk

    results, errors = run_concurrently(upload, 5)
    assert errors == [None] * 5
    assert len(set(results)) == 1
    assert CandidateDocument.objects.filter(candidate=candidate).count() == 1


def test_every_concurrent_change_gets_its_own_profile_version(candidate, run_concurrently):
    def add(i):
        with transaction.atomic():
            services.add_fact(candidate, "skill", {"name": f"skill-{i}"})

    results, errors = run_concurrently(add, 10)
    assert errors == [None] * 10
    assert Candidate.objects.get(pk=candidate.pk).profile_version == 10
