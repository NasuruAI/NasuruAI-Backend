"""The jobs API: listing only what passed, saying what was left out, saves, and moderation."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from jobs_support import make_feed, make_posting, salary_rules, uk_register
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.jobs import services
from apps.jobs.models import Employer, Job, SavedJob
from apps.taskq import api as taskq
from apps.taskq.models import TaskRun

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def board(make_staff):
    """Four GB jobs: high trust, caution, scam (hidden) and a German-speaking DE one."""
    salary_rules(make_staff("approver@nasuru.com", can_research=True))
    uk_register("Acme")
    feed = make_feed()
    postings = [
        make_posting(feed, "1", title="Data Analyst"),
        make_posting(feed, "2", title="Senior Data Engineer", company="Nobody Ltd"),
        make_posting(
            feed,
            "3",
            title="Data Clerk",
            description_text="Pay a registration fee to start. Visa guaranteed!",
        ),
        make_posting(
            feed,
            "4",
            title="Datenanalyst",
            countries=["DE"],
            location_text="Berlin",
            description_text="Fließende Deutschkenntnisse erforderlich.",
            salary_currency="EUR",
        ),
    ]
    services.process_postings([p.pk for p in postings])
    taskq.drain()
    return {job.title: job for job in Job.objects.all()}


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate, "work", {"title": "Data Analyst", "employer": "Bank", "skills": ["SQL"]}
    )
    return candidate


@pytest.fixture
def moderator(make_staff):
    client = APIClient()
    client.force_authenticate(make_staff("mod@nasuru.com", can_moderate_listings=True))
    return client


def test_listing_needs_a_destination(ai_client):
    response = ai_client.get(f"{BASE}/jobs/")
    assert response.status_code == 400 and response.data["code"] == "no_destination"


def test_only_verified_jobs_are_listed_and_the_rest_are_counted(ai_client, candidate, board):
    response = ai_client.get(f"{BASE}/jobs/")
    assert response.status_code == 200
    assert [job["title"] for job in response.data["results"]] == ["Data Analyst"]
    top = response.data["results"][0]
    assert top["trust_band"] == "high" and top["fit"]["reasons"][0].startswith("Close to your experience")
    assert response.data["not_shown"] == {
        "failed_verification": 1,
        "caution": 1,
        "being_checked": 0,
        "needs_german": 0,
    }
    assert "1 failed our checks" in response.data["explanation"]

    with_caution = ai_client.get(f"{BASE}/jobs/", {"include_caution": "true"}).data
    assert {job["title"] for job in with_caution["results"]} == {"Data Analyst", "Senior Data Engineer"}


def test_german_only_jobs_are_left_out_and_counted(ai_client, candidate, board):
    response = ai_client.get(f"{BASE}/jobs/", {"country": "DE", "include_caution": "true"})
    assert response.data["results"] == [] and response.data["not_shown"]["needs_german"] == 1
    assert "need German at B2" in response.data["explanation"]


def test_search_filters_by_title_and_sort_orders(ai_client, candidate, board):
    found = ai_client.get(f"{BASE}/jobs/", {"q": "engineer", "include_caution": "1"}).data["results"]
    assert [job["title"] for job in found] == ["Senior Data Engineer"]
    by_trust = ai_client.get(f"{BASE}/jobs/", {"include_caution": "1", "sort": "trust"}).data["results"]
    assert [job["title"] for job in by_trust] == ["Data Analyst", "Senior Data Engineer"]


def test_detail_shows_every_check_with_its_evidence(ai_client, candidate, board):
    job = board["Data Analyst"]
    data = ai_client.get(f"{BASE}/jobs/{job.pk}/").data
    assert [check["check"] for check in data["checks"]] == [
        "can_sponsor",
        "company_real",
        "on_employer_site",
        "salary_threshold",
        "scam_flags",
    ]
    assert all(check["evidence"] for check in data["checks"])
    assert data["fit"]["excluded"] == "" and data["saved"] is False
    assert ai_client.get(f"{BASE}/jobs/{board['Data Clerk'].pk}/").status_code == 404


def test_saving_is_idempotent_and_saved_jobs_outlive_closure(ai_client, candidate, board):
    job = board["Data Analyst"]
    assert ai_client.post(f"{BASE}/jobs/{job.pk}/save/").status_code == 201
    assert ai_client.post(f"{BASE}/jobs/{job.pk}/save/").status_code == 200
    assert SavedJob.objects.count() == 1
    assert ai_client.get(f"{BASE}/jobs/").data["results"][0]["saved"] is True

    Job.objects.filter(pk=job.pk).update(closed_at=timezone.now(), visible=False)
    [saved] = ai_client.get(f"{BASE}/me/saved-jobs/").data["results"]
    assert (saved["closed"], saved["available"]) == (True, False)
    assert ai_client.delete(f"{BASE}/jobs/{job.pk}/save/").status_code == 204
    assert SavedJob.objects.count() == 0


def test_candidates_cannot_save_hidden_jobs(ai_client, candidate, board):
    assert ai_client.post(f"{BASE}/jobs/{board['Data Clerk'].pk}/save/").status_code == 404


# --- Staff ------------------------------------------------------------------------------------


def test_moderation_needs_the_listings_permission(ai_client, researcher_client, moderator, board):
    assert ai_client.get(f"{BASE}/staff/jobs/").status_code == 403
    assert researcher_client.get(f"{BASE}/staff/jobs/").status_code == 403
    assert moderator.get(f"{BASE}/staff/jobs/").status_code == 200


def test_hiding_and_unhiding_a_job(ai_client, candidate, moderator, board):
    job = board["Data Analyst"]
    hidden = moderator.post(
        f"{BASE}/staff/jobs/{job.pk}/hide/", {"note": "Reported as a sham role"}, format="json"
    )
    assert (hidden.data["hidden_by_moderator"], hidden.data["visible"]) == (True, False)
    assert ai_client.get(f"{BASE}/jobs/").data["results"] == []
    shown = moderator.post(f"{BASE}/staff/jobs/{job.pk}/unhide/", {}, format="json")
    assert shown.data["visible"] is True


def test_blocking_an_employer_hides_its_jobs_and_rechecks_them(ai_client, candidate, moderator, board):
    employer = board["Data Analyst"].employer
    response = moderator.patch(
        f"{BASE}/staff/employers/{employer.pk}/",
        {"is_blocked": True, "domain": "https://www.acme.com/"},
        format="json",
    )
    assert response.status_code == 200 and response.data["domain"] == "acme.com"
    assert not Job.objects.filter(employer=employer, visible=True).exists()
    assert TaskRun.objects.filter(kind="jobs.verify", state="pending").exists()
    taskq.drain()
    assert Job.objects.get(pk=board["Data Analyst"].pk).visible is False
    assert "confirmed-scam list" in board["Data Analyst"].checks.get(kind="scam_flags").evidence

    moderator.patch(f"{BASE}/staff/employers/{employer.pk}/", {"is_blocked": False}, format="json")
    taskq.drain()
    assert Employer.objects.get(pk=employer.pk).is_blocked is False
    assert Job.objects.get(pk=board["Data Analyst"].pk).visible is True


def test_staff_can_queue_a_recheck(moderator, board):
    job = board["Data Analyst"]
    assert moderator.post(f"{BASE}/staff/jobs/{job.pk}/reverify/").status_code == 202
    assert TaskRun.objects.filter(kind="jobs.verify", subject=str(job.pk), state="pending").count() == 1


def test_a_stale_listing_is_not_listed_after_it_closes(ai_client, candidate, board):
    posting = board["Data Analyst"].sources.get().posting
    posting.closed_at = timezone.now() - timedelta(minutes=1)
    posting.salary_min = Decimal("1")
    posting.save()
    services.process_postings([posting.pk])
    taskq.drain()
    assert ai_client.get(f"{BASE}/jobs/").data["results"] == []
