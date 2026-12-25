"""The dashboard: one read that sums up the candidate's plan, applications,
deadlines, documents, practice and profile, newest activity first."""

from datetime import timedelta

import pytest
from django.utils import timezone
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.candidates import dashboard
from apps.candidates import services as candidate_services
from apps.candidates.models import ProfileFact
from apps.coaching.models import Session
from apps.jobs import services as job_services
from apps.jobs.models import Job, SavedJob
from apps.pathways.models import Todo
from apps.tracking.models import Application, Event

pytestmark = pytest.mark.django_db

URL = "/api/ai/v1/me/dashboard/"


@pytest.fixture
def job():
    job_services.process_postings([make_posting(make_feed()).pk])
    settle()
    return Job.objects.get()


@pytest.fixture
def candidate(ai_user):
    ai_user.first_name = "Ada"
    ai_user.save(update_fields=["first_name"])
    return candidate_services.get_or_create_candidate(ai_user)


def test_a_new_candidate_gets_an_empty_but_complete_dashboard(ai_client, candidate):
    body = ai_client.get(URL).json()
    assert body["first_name"] == "Ada"
    assert body["plan"] is None
    assert body["todos"] == {"open": 0, "done": 0, "total": 0, "next": []}
    assert body["tracker"]["active"] == 0
    assert body["deadlines"] == {"upcoming": 0, "next": []}
    assert body["documents"]["uploaded"] == 0
    assert body["jobs"] == {"saved": 0, "alerts_on": True, "answer_packs": 0}
    assert body["practice"]["sessions"] == 0
    assert body["profile"] == {"confirmed": 0, "to_check": 0, "shared": False, "views": 0}
    assert body["subscription"]["paid"] is False
    assert body["journey"]["quests_total"] > 0
    assert body["activity"] == []


def test_it_sums_up_what_the_candidate_is_doing(ai_client, candidate, job):
    now = timezone.now()
    Todo.objects.create(candidate=candidate, key="a", title="Book IELTS", sort_order=1)
    Todo.objects.create(candidate=candidate, key="b", title="Get police certificate", sort_order=2)
    Todo.objects.create(
        candidate=candidate, key="c", title="Pass NMC CBT", status=Todo.Status.DONE, done_at=now
    )
    card = Application.objects.create(
        candidate=candidate,
        kind="job",
        job=job,
        title="Staff nurse",
        organisation="NHS Trust",
        country="GB",
        state="interview",
    )
    Event.objects.create(
        application=card, from_state="applied", to_state="interview", version=2, actor="candidate"
    )
    SavedJob.objects.create(candidate=candidate, job=job)
    Session.objects.create(candidate=candidate, kind="job", status=Session.Status.COMPLETE)
    ProfileFact.objects.create(
        candidate=candidate,
        kind="skill",
        data={"name": "Triage"},
        status=ProfileFact.Status.UNCONFIRMED,
        origin=ProfileFact.Origin.ENTERED,
    )

    body = ai_client.get(URL).json()
    assert body["todos"]["open"] == 2 and body["todos"]["done"] == 1
    assert [t["title"] for t in body["todos"]["next"]] == ["Book IELTS", "Get police certificate"]
    assert body["tracker"]["active"] == 1
    assert body["tracker"]["interviews"] == 1
    assert body["tracker"]["applied"] == 1
    assert body["tracker"]["recent"][0]["state_label"] == "Interview"
    assert body["jobs"]["saved"] == 1
    assert body["practice"] == {**body["practice"], "sessions": 1, "completed": 1}
    assert body["profile"]["to_check"] == 1
    texts = [item["text"] for item in body["activity"]]
    assert "Done: Pass NMC CBT" in texts
    assert "Staff nurse: Interview" in texts
    assert "Finished an interview practice" in texts


def test_closed_applications_leave_the_active_count(ai_client, candidate, job):
    Application.objects.create(
        candidate=candidate, kind="job", job=job, title="X", organisation="Y", country="GB", state="rejected"
    )
    assert ai_client.get(URL).json()["tracker"]["active"] == 0


def test_one_broken_section_does_not_take_the_dashboard_down(ai_client, candidate, monkeypatch):
    def boom(_candidate):
        raise RuntimeError("table missing")

    monkeypatch.setitem(dashboard.SECTIONS, "practice", boom)
    body = ai_client.get(URL).json()
    assert body["practice"] is None
    assert body["todos"] is not None


def test_documents_running_out_are_called_out(ai_client, candidate):
    from apps.candidates.models import CandidateDocument

    soon = timezone.localdate() + timedelta(days=30)
    CandidateDocument.objects.create(
        candidate=candidate,
        kind="passport_bio",
        file="x.pdf",
        original_filename="p.pdf",
        content_type="application/pdf",
        size_bytes=1,
        sha256="a" * 64,
        label="Passport",
        expires_on=soon,
    )
    docs = ai_client.get(URL).json()["documents"]
    assert docs["uploaded"] == 1
    assert docs["expiring"][0]["name"] == "Passport"
    assert docs["expiring"][0]["expired"] is False


def test_it_needs_a_login():
    assert APIClient().get(URL).status_code in (401, 403)
