"""/api/ai/v1/me/… — the candidate's own profile over HTTP."""

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from rest_framework.test import APIClient

from apps.candidates import services
from apps.candidates.models import DestinationChoice, OccupationCode, ProfileFact

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"
PDF = b"%PDF-1.4\n%%EOF\n"


def pdf(content=PDF):
    return SimpleUploadedFile("cv.pdf", content, content_type="application/pdf")


@pytest.fixture
def candidate(ai_user):
    return services.get_or_create_candidate(ai_user)


def test_everything_needs_a_login():
    client = APIClient()
    for path in ("me/", "me/facts/", "me/documents/", "me/destination/", "me/questionnaire/"):
        assert client.get(f"{BASE}/{path}").status_code == 401


def test_me_creates_the_candidate_on_first_visit(ai_client, ai_user):
    body = ai_client.get(f"{BASE}/me/").json()
    assert body["email"] == ai_user.email
    assert body["origin_country"] == "NG"
    assert body["destination"] is None
    assert body["counts"] == {"documents": 0, "facts_unconfirmed": 0, "facts_confirmed": 0}


def test_upload_answers_202_then_recognises_the_same_file(ai_client):
    first = ai_client.post(f"{BASE}/me/documents/", {"file": pdf(), "kind": "cv"}, format="multipart")
    assert first.status_code == 202
    assert first.json()["status"] == "extracting"
    assert first.json()["extraction_task_id"]
    second = ai_client.post(f"{BASE}/me/documents/", {"file": pdf(), "kind": "cv"}, format="multipart")
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert len(ai_client.get(f"{BASE}/me/documents/").json()) == 1


def test_a_bad_upload_says_why(ai_client):
    bad = SimpleUploadedFile("cv.pdf", b"not a pdf", content_type="application/pdf")
    response = ai_client.post(f"{BASE}/me/documents/", {"file": bad, "kind": "cv"}, format="multipart")
    assert (response.status_code, response.json()["code"]) == (400, "upload_rejected")


def test_documents_are_private(ai_client, django_user_model):
    other = services.get_or_create_candidate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    theirs = services.add_document(other, pdf(), "cv").document
    assert ai_client.get(f"{BASE}/me/documents/{theirs.pk}/").status_code == 404
    assert ai_client.delete(f"{BASE}/me/documents/{theirs.pk}/").status_code == 404


def test_delete_a_document(ai_client, candidate):
    document = services.add_document(candidate, pdf(), "cv").document
    assert ai_client.delete(f"{BASE}/me/documents/{document.pk}/").status_code == 204
    assert not candidate.documents.exists()


def test_the_fact_lifecycle_over_http(ai_client, candidate):
    created = ai_client.post(
        f"{BASE}/me/facts/", {"kind": "skill", "data": {"name": "SQL"}}, format="json"
    ).json()
    assert created["status"] == "confirmed" and created["origin"] == "entered"

    extracted = ProfileFact.objects.create(
        candidate=candidate, kind="skill", data={"name": "Python"}, origin="extracted"
    )
    listed = ai_client.get(f"{BASE}/me/facts/?status=unconfirmed").json()
    assert [fact["id"] for fact in listed] == [str(extracted.pk)]

    confirmed = ai_client.post(f"{BASE}/me/facts/{extracted.pk}/confirm/", {"version": 1}, format="json")
    assert confirmed.json()["version"] == 2

    stale = ai_client.patch(
        f"{BASE}/me/facts/{extracted.pk}/", {"version": 1, "data": {"name": "R"}}, format="json"
    )
    assert stale.status_code == 409
    assert stale.json()["code"] == "version_conflict"
    assert stale.json()["current"]["data"] == {"name": "Python"}

    invalid = ai_client.patch(
        f"{BASE}/me/facts/{extracted.pk}/", {"version": 2, "data": {"nam": "R"}}, format="json"
    )
    assert (invalid.status_code, invalid.json()["code"]) == (400, "invalid_fact")

    rejected = ai_client.post(f"{BASE}/me/facts/{extracted.pk}/reject/", {"version": 2}, format="json")
    assert rejected.json()["status"] == "rejected"


def test_bulk_confirm_refuses_until_everything_was_viewed(ai_client, candidate):
    facts = [
        ProfileFact.objects.create(candidate=candidate, kind="skill", data={"name": n}, origin="extracted")
        for n in ("SQL", "R")
    ]
    refused = ai_client.post(f"{BASE}/me/facts/confirm-viewed/")
    assert refused.status_code == 409
    assert set(refused.json()["fact_ids"]) == {str(f.pk) for f in facts}

    ai_client.post(f"{BASE}/me/facts/viewed/", {"ids": [str(f.pk) for f in facts]}, format="json")
    assert ai_client.post(f"{BASE}/me/facts/confirm-viewed/").json() == {"confirmed": 2}


def test_the_questionnaire_validates_answers(ai_client):
    too_young = (timezone.localdate() - timedelta(days=365 * 10)).isoformat()
    assert (
        ai_client.patch(f"{BASE}/me/questionnaire/", {"date_of_birth": too_young}, format="json").status_code
        == 400
    )
    contradiction = {"previous_refusals": False, "refusals": [{"country": "GB", "year": 2023}]}
    assert ai_client.patch(f"{BASE}/me/questionnaire/", contradiction, format="json").status_code == 400
    ok = ai_client.patch(
        f"{BASE}/me/questionnaire/",
        {
            "nationality": "ng",
            "previous_refusals": True,
            "refusals": [{"country": "gb", "year": 2023, "visa_type": "Visitor"}],
        },
        format="json",
    )
    assert ok.status_code == 200
    assert ok.json()["nationality"] == "NG"
    assert ok.json()["refusals"][0]["country"] == "GB"


def test_destination_switch_rules_over_http(ai_client, candidate):
    first = ai_client.post(f"{BASE}/me/destination/", {"country": "DE"}, format="json").json()
    assert first["active"]["name"] == "Germany"
    assert first["in_first_choice_grace"] is True

    DestinationChoice.objects.filter(candidate=candidate).update(chosen_at=timezone.now() - timedelta(days=3))
    refused = ai_client.post(f"{BASE}/me/destination/", {"country": "CA"}, format="json")
    assert refused.status_code == 409
    assert refused.json()["code"] == "switch_too_soon"
    assert refused.json()["next_switch_allowed_at"]

    unsupported = ai_client.post(f"{BASE}/me/destination/", {"country": "AU"}, format="json")
    assert (unsupported.status_code, unsupported.json()["code"]) == (400, "unsupported_destination")


def test_a_retried_destination_request_replays(ai_client):
    headers = {"HTTP_IDEMPOTENCY_KEY": "choose-1"}
    first = ai_client.post(f"{BASE}/me/destination/", {"country": "NL"}, format="json", **headers)
    again = ai_client.post(f"{BASE}/me/destination/", {"country": "NL"}, format="json", **headers)
    assert again["Idempotent-Replayed"] == "true"
    assert first.json() == again.json()


def test_occupation_endpoints(ai_client, candidate):
    OccupationCode.objects.create(system="isco08", code="2512", title="Software developers")
    assert ai_client.get(f"{BASE}/me/occupation/").status_code == 404
    found = ai_client.get(f"{BASE}/occupations/search/?q=software&system=isco08").json()
    assert found[0]["code"] == "2512"
    unknown = ai_client.post(f"{BASE}/me/occupation/", {"system": "isco08", "code": "0000"}, format="json")
    assert unknown.status_code == 400
    chosen = ai_client.post(f"{BASE}/me/occupation/", {"system": "isco08", "code": "2512"}, format="json")
    assert chosen.status_code == 201
    assert ai_client.get(f"{BASE}/me/occupation/").json()["title"] == "Software developers"
    services.add_fact(
        candidate, "work", {"title": "Software developer", "employer": "Andela", "current": True}
    )
    assert ai_client.get(f"{BASE}/me/occupation/suggestions/").json()[0]["code"] == "2512"


def test_the_candidate_can_see_exactly_what_the_rules_see(ai_client, candidate):
    ProfileFact.objects.create(candidate=candidate, kind="skill", data={"name": "hidden"}, origin="extracted")
    services.add_fact(candidate, "skill", {"name": "SQL"})
    body = ai_client.get(f"{BASE}/me/profile/").json()
    assert body["skills"] == ["SQL"]
    assert body["profile_version"] == 1


def test_onboarding_completes_once_a_destination_is_chosen(ai_client, candidate):
    url = f"{BASE}/me/onboarding/complete/"
    refused = ai_client.post(url)
    assert (refused.status_code, refused.json()["code"]) == (400, "no_destination")
    assert ai_client.get(f"{BASE}/me/").json()["onboarding_completed_at"] is None

    services.choose_destination(candidate, "DE")
    first = ai_client.post(url)
    assert first.status_code == 200
    completed_at = first.json()["onboarding_completed_at"]
    assert completed_at is not None
    # A second "Build my plan" keeps the first completion time.
    assert ai_client.post(url).json()["onboarding_completed_at"] == completed_at
