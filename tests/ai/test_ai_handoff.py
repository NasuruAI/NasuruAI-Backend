"""US-404: hand off to a human if I want (M4-7)."""

from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.catalogue import handoff
from apps.catalogue.models import AgencyHandoff, Institution, Programme
from apps.notifications.models import Notification
from apps.sources.models import Source

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"


@pytest.fixture
def programme(db):
    source = Source.objects.create(name="Official data", url="https://data.example.gov/", country="GB")
    institution = Institution.objects.create(
        name="Example University",
        normalized_name="example university",
        country="GB",
        city="London",
        source=source,
    )
    return Programme.objects.create(
        institution=institution,
        name="MSc Data Science",
        level="master",
        subject="Data Science",
        duration_months=12,
        tuition_amount=Decimal("20000"),
        tuition_currency="GBP",
        source=source,
    )


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    return candidate


@pytest.fixture
def counsellor(make_staff):
    return make_staff("counsellor@nasuru.com", role="counsellor", can_manage_students=True)


@pytest.fixture
def staff_client(counsellor):
    client = APIClient()
    client.force_authenticate(counsellor)
    return client


def consented(**extra):
    return {"consent": True, "disclosure_version": handoff.DISCLOSURE_VERSION} | extra


# --- The disclosure -----------------------------------------------------------------


def test_the_disclosure_says_sister_company_and_commission(ai_client):
    body = ai_client.get(f"{BASE}/handoff/disclosure/").json()
    assert body["version"] == handoff.DISCLOSURE_VERSION
    assert "sister company" in body["text"]
    assert "commission" in body["text"]


# --- Only after an explicit opt-in --------------------------------------------------


@pytest.mark.parametrize(
    "payload, code",
    [
        ({"consent": False, "disclosure_version": handoff.DISCLOSURE_VERSION}, "consent_required"),
        ({"consent": True, "disclosure_version": "2020-01-01"}, "disclosure_changed"),
    ],
)
def test_no_referral_without_consent_to_the_current_disclosure(
    ai_client, candidate, counsellor, payload, code
):
    response = ai_client.post(f"{BASE}/me/handoffs/", payload, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == code
    assert not AgencyHandoff.objects.exists()
    assert not Notification.objects.filter(recipient=counsellor).exists()


def test_consent_is_required_as_a_field(ai_client, candidate):
    response = ai_client.post(
        f"{BASE}/me/handoffs/", {"disclosure_version": handoff.DISCLOSURE_VERSION}, format="json"
    )
    assert response.status_code == 400
    assert not AgencyHandoff.objects.exists()


def test_an_opt_in_creates_the_referral_and_records_what_was_agreed(
    ai_client, candidate, programme, counsellor, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = ai_client.post(
            f"{BASE}/me/handoffs/",
            consented(programme_ids=[str(programme.pk)], message="Please help with my MSc applications."),
            format="json",
        )
    assert response.status_code == 201
    body = response.json()
    assert body["status"] == "requested"
    assert body["disclosure_version"] == handoff.DISCLOSURE_VERSION and body["consented_at"]
    assert body["programmes"][0]["name"] == "MSc Data Science"
    notice = Notification.objects.get(recipient=counsellor, channel="in_app")
    assert "asked the agency" in notice.body


def test_the_assigned_counsellor_alone_is_told(
    ai_client, candidate, make_staff, counsellor, django_capture_on_commit_callbacks
):
    mine = make_staff("mine@nasuru.com", role="counsellor", can_manage_students=True)
    profile = candidate.user.student_profile
    profile.assigned_counsellor = mine
    profile.save()
    with django_capture_on_commit_callbacks(execute=True):
        ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json")
    assert Notification.objects.filter(recipient=mine).exists()
    assert not Notification.objects.filter(recipient=counsellor).exists()


def test_an_unknown_programme_is_refused(ai_client, candidate):
    response = ai_client.post(
        f"{BASE}/me/handoffs/",
        consented(programme_ids=["00000000-0000-0000-0000-000000000000"]),
        format="json",
    )
    assert response.json()["code"] == "unknown_programme"


# --- One open request, withdrawable ----------------------------------------------------


def test_one_open_request_at_a_time(ai_client, candidate):
    assert ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").status_code == 201
    again = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json")
    assert again.status_code == 409 and again.json()["code"] == "already_open"


def test_withdrawing_closes_it_and_allows_a_new_one(ai_client, candidate):
    first = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").json()
    withdrawn = ai_client.post(f"{BASE}/me/handoffs/{first['id']}/withdraw/")
    assert withdrawn.status_code == 200 and withdrawn.json()["status"] == "withdrawn"
    assert ai_client.post(f"{BASE}/me/handoffs/{first['id']}/withdraw/").json()["code"] == "not_open"
    assert ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").status_code == 201
    assert len(ai_client.get(f"{BASE}/me/handoffs/").json()) == 2


def test_nobody_else_can_withdraw_my_request(ai_client, candidate, django_user_model):
    mine = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").json()
    other = APIClient()
    other.force_authenticate(django_user_model.objects.create_user("x@example.com", "pass-word-1234"))
    assert other.post(f"{BASE}/me/handoffs/{mine['id']}/withdraw/").json()["code"] == "not_open"


# --- The agency's queue -------------------------------------------------------------------


def test_counsellors_see_only_the_consented_summary(ai_client, candidate, programme, staff_client):
    ai_client.post(f"{BASE}/me/handoffs/", consented(programme_ids=[str(programme.pk)]), format="json")
    rows = staff_client.get(f"{BASE}/staff/handoffs/").json()["results"]
    assert len(rows) == 1
    row = rows[0]
    assert row["email"] == "chidinma@example.com" and row["destination"] == "GB"
    assert row["programmes"][0]["institution"] == "Example University"
    assert set(row) == {
        "id", "status", "candidate_name", "email", "phone", "destination", "programmes", "message",
        "disclosure_version", "consented_at", "assigned_to", "staff_note", "closed_at", "created_at",
    }  # fmt: skip


def test_staff_move_a_request_on_but_cannot_withdraw_it(ai_client, candidate, staff_client, counsellor):
    created = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").json()
    url = f"{BASE}/staff/handoffs/{created['id']}/"
    moved = staff_client.patch(
        url,
        {"status": "in_progress", "assigned_to": str(counsellor.pk), "staff_note": "Called"},
        format="json",
    )
    assert moved.status_code == 200
    assert moved.json()["status"] == "in_progress" and moved.json()["staff_note"] == "Called"
    assert staff_client.patch(url, {"status": "withdrawn"}, format="json").status_code == 400
    closed = staff_client.patch(url, {"status": "closed"}, format="json").json()
    assert closed["status"] == "closed" and closed["closed_at"]


def test_a_withdrawn_request_stays_withdrawn(ai_client, candidate, staff_client):
    created = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").json()
    ai_client.post(f"{BASE}/me/handoffs/{created['id']}/withdraw/")
    response = staff_client.patch(
        f"{BASE}/staff/handoffs/{created['id']}/", {"status": "closed"}, format="json"
    )
    assert response.status_code == 400


def test_the_queue_needs_can_manage_students(ai_client, make_staff):
    researcher = APIClient()
    researcher.force_authenticate(make_staff("r@nasuru.com", can_research=True))
    assert researcher.get(f"{BASE}/staff/handoffs/").status_code == 403
    assert ai_client.get(f"{BASE}/staff/handoffs/").status_code == 403


def test_assigning_to_a_student_is_refused(ai_client, candidate, staff_client, ai_user):
    created = ai_client.post(f"{BASE}/me/handoffs/", consented(), format="json").json()
    response = staff_client.patch(
        f"{BASE}/staff/handoffs/{created['id']}/", {"assigned_to": str(ai_user.pk)}, format="json"
    )
    assert response.status_code == 400
