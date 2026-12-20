"""The extension API (M3-9, US-304): pairing, a token that opens nothing but the
extension's endpoints, and matching the page's fields without a model."""

from datetime import timedelta

import pytest
from django.utils import timezone
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.answerpacks import extension
from apps.answerpacks.models import (
    Answer,
    AnswerPack,
    ExtensionPairing,
    ExtensionToken,
    FormField,
    FormSchema,
)
from apps.candidates import services as candidate_services
from apps.jobs import services as job_services
from apps.jobs.models import Job

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"
PAGE = "https://boards.greenhouse.io/acme/jobs/4012345"


@pytest.fixture
def paired(ai_client, ai_user):
    code = ai_client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    response = APIClient().post(
        f"{BASE}/extension/pair/", {"code": code, "device_label": "Chrome on laptop"}, format="json"
    )
    assert response.status_code == 201
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Extension {response.data['token']}")
    return client


@pytest.fixture
def job():
    posting = make_posting(make_feed(), "4012345", apply_url=PAGE)
    job_services.process_postings([posting.pk])
    settle()
    return Job.objects.get()


@pytest.fixture
def pack(ai_user, job):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    schema = FormSchema.objects.create(
        job=job, posting_hash="v1", ats="greenhouse", extractor="greenhouse-api/1", status="ready"
    )
    pack = AnswerPack.objects.create(
        candidate=candidate, job=job, form_schema=schema, profile_version=0, status="ready"
    )
    why = FormField.objects.create(
        schema=schema,
        key="q1",
        label="Why do you want to work at Acme?",
        field_type="textarea",
        category="free_text",
        order=0,
    )
    Answer.objects.create(
        pack=pack, field=why, kind="written", value="Because of the data team.", source="Written from 2 facts"
    )
    return pack


# --- Pairing ----------------------------------------------------------------------------------


def test_a_pairing_code_is_six_digits_hashed_single_use_and_replaced_by_a_new_one(ai_client):
    first = ai_client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    assert len(first) == 6 and first.isdigit()
    assert not ExtensionPairing.objects.filter(code_hash=first).exists()  # only the hash is stored
    second = ai_client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    anonymous = APIClient()
    if first != second:
        assert anonymous.post(f"{BASE}/extension/pair/", {"code": first}, format="json").status_code == 400
    assert anonymous.post(f"{BASE}/extension/pair/", {"code": second}, format="json").status_code == 201
    reused = anonymous.post(f"{BASE}/extension/pair/", {"code": second}, format="json")
    assert reused.status_code == 400 and reused.data["code"] == "pairing_failed"


def test_an_expired_code_fails(ai_client):
    code = ai_client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    ExtensionPairing.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert APIClient().post(f"{BASE}/extension/pair/", {"code": code}, format="json").status_code == 400


def test_the_token_is_shown_once_and_stored_hashed(paired, ai_client):
    token = ExtensionToken.objects.get()
    assert (
        token.scopes == ["answerpacks:read", "forms:extract", "tracking:write"]
        and len(token.token_hash) == 64
    )
    listed = ai_client.get(f"{BASE}/me/extension/tokens/").data
    assert (
        listed[0]["device_label"] == "Chrome on laptop"
        and "token" not in listed[0]
        and listed[0]["active"] is True
    )


# --- Least privilege ---------------------------------------------------------------------------


def test_the_token_opens_the_extension_endpoints(paired):
    me = paired.get(f"{BASE}/extension/me/")
    assert me.status_code == 200 and me.data["user"]["email"] == "chidinma@example.com"
    assert paired.get(f"{BASE}/extension/packs/").status_code == 200


@pytest.mark.parametrize(
    "path",
    [
        "/api/ai/v1/me/documents/",
        "/api/ai/v1/me/profile/",
        "/api/ai/v1/me/subscription/",
        "/api/ai/v1/me/funds-checks/",
        "/api/ai/v1/me/applications/",
        "/api/notifications/",
    ],
)
def test_the_token_opens_nothing_else(paired, path):
    assert paired.get(path).status_code == 401


def test_a_session_token_cannot_use_extension_endpoints(ai_client):
    assert ai_client.get(f"{BASE}/extension/me/").status_code in (401, 403)


def test_revoked_expired_and_under_scoped_tokens_are_refused(paired, ai_client):
    token = ExtensionToken.objects.get()
    ExtensionToken.objects.update(scopes=["answerpacks:read"])
    assert (
        paired.post(f"{BASE}/extension/match/", {"url": PAGE, "fields": []}, format="json").status_code == 403
    )
    ExtensionToken.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    assert paired.get(f"{BASE}/extension/me/").status_code == 401
    ExtensionToken.objects.update(expires_at=timezone.now() + timedelta(days=1))
    assert ai_client.delete(f"{BASE}/me/extension/tokens/{token.pk}/").status_code == 204
    assert paired.get(f"{BASE}/extension/me/").status_code == 401


# --- Matching ---------------------------------------------------------------------------------


FIELDS = [
    {"key": "first_name", "label": "First Name *", "type": "text"},
    {"key": "why", "label": "Why do you want to work at Acme?", "type": "textarea"},
    {
        "key": "sponsor",
        "label": "Will you require visa sponsorship?",
        "type": "select",
        "options": [{"label": "Yes", "value": "1"}, {"label": "No", "value": "0"}],
    },
    {"key": "pw", "label": "Create a password", "type": "password"},
    {"key": "card", "label": "Card number", "type": "text"},
    {"key": "code", "label": "Enter the one-time code", "type": "text", "autocomplete": "one-time-code"},
]


def test_fields_match_the_pack_for_this_job_and_the_rest_are_answered_live(paired, pack, fake_llm):
    response = paired.post(
        f"{BASE}/extension/match/", {"url": PAGE + "?gh_src=abc", "fields": FIELDS}, format="json"
    )
    assert response.status_code == 200
    data = response.data
    assert data["job"]["title"] == "Data Analyst" and data["pack_id"] == str(pack.pk)
    by_key = {f["key"]: f for f in data["fields"]}
    assert (by_key["why"]["from"], by_key["why"]["value"]) == ("pack", "Because of the data team.")
    assert (
        by_key["first_name"]["from"],
        by_key["first_name"]["value"],
        by_key["first_name"]["fillable"],
    ) == ("live", "Chidinma", True)
    assert by_key["sponsor"]["kind"] == "you_answer" and by_key["sponsor"]["fillable"] is False
    assert set(by_key) == {"first_name", "why", "sponsor"} and data["excluded_sensitive_fields"] == 3
    assert fake_llm.calls() == []  # no model call on the live path


def test_an_unknown_page_still_gets_factual_answers_and_asks_for_a_pack_for_essays(paired, ai_user):
    candidate_services.get_or_create_candidate(ai_user)
    data = paired.post(
        f"{BASE}/extension/match/",
        {"url": "https://careers.example.org/apply/99", "fields": FIELDS[:2]},
        format="json",
    ).data
    assert data["job"] is None and data["pack_id"] is None
    by_key = {f["key"]: f for f in data["fields"]}
    assert by_key["first_name"]["value"] == "Chidinma" and by_key["why"]["kind"] == "needs_pack"


def test_the_job_is_found_from_the_posting_id_in_the_url(job):
    assert extension.find_job("https://boards.greenhouse.io/embed/job_app?for=acme&token=4012345") == job
    assert extension.find_job("https://evil.example.com/acme/4012345") is None
