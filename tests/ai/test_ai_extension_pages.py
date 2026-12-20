"""The extension on sites Nasuru doesn't list: written answers from the page,
scam signs in its own words, and saving the job to the board."""

import pytest
from django.core.management import call_command
from jobs_support import settle
from rest_framework.test import APIClient

from apps.answerpacks import write
from apps.answerpacks.models import ExtensionToken, PageAnswers
from apps.billing.models import UsageCounter
from apps.candidates import services as candidate_services
from apps.tracking.models import Application

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"
PAGE = "https://careers.example-hospital.co.uk/jobs/staff-nurse-123"
POSTING = "Staff Nurse, Ward 7. We are looking for a registered nurse to join our acute medical ward."


@pytest.fixture
def plans(db):
    call_command("seed_plans")


@pytest.fixture
def candidate(ai_user, plans):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.add_fact(
        candidate,
        "work",
        {"title": "Staff Nurse", "employer": "LUTH", "start": "2019-01", "current": True},
    )
    return candidate


@pytest.fixture
def paired(ai_client, ai_user):
    code = ai_client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    response = APIClient().post(f"{BASE}/extension/pair/", {"code": code}, format="json")
    assert response.status_code == 201
    assert "tracking:write" in response.data["scopes"]
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Extension {response.data['token']}")
    return client


def answer_for(candidate):
    fact = str(candidate.facts.get(kind="work").pk)
    text = (
        "I have worked as a staff nurse at LUTH since 2019. The acute medical ward is where I want to grow."
    )
    first, second = write.sentences(text)
    return {
        "answer": text,
        "claims": [{"sentence": first, "sources": [fact]}, {"sentence": second, "sources": ["job"]}],
    }


def ask(client, questions=None):
    return client.post(
        f"{BASE}/extension/write/",
        {
            "url": PAGE,
            "title": "Staff Nurse, Ward 7",
            "job_text": POSTING,
            "questions": questions
            or [{"key": "why", "label": "Why do you want this role?", "max_length": 800}],
        },
        format="json",
    )


# --- Written answers ---------------------------------------------------------------------------


def test_answers_are_written_from_confirmed_facts_and_the_page(paired, candidate, fake_llm):
    fake_llm.script(write.WRITE_PURPOSE, answer_for(candidate))
    response = ask(paired)
    assert response.status_code == 202
    assert "hasn't checked this employer" in response.data["notice"]
    settle()

    done = paired.get(f"{BASE}/extension/write/{response.data['id']}/").data
    assert done["status"] == "ready"
    [answer] = done["answers"]
    assert answer["key"] == "why" and answer["kind"] == "written"
    assert answer["value"].startswith("I have worked as a staff nurse")
    # The page itself is the job the writer reads.
    prompt = fake_llm.calls(write.WRITE_PURPOSE)[0].messages[0]["content"]
    assert "acute medical ward" in prompt and "Why do you want this role?" in prompt


def test_one_page_costs_one_answer_pack_however_often_it_is_asked(paired, candidate, fake_llm):
    fake_llm.script(write.WRITE_PURPOSE, answer_for(candidate))
    first = ask(paired)
    settle()
    again = ask(paired)
    assert again.status_code == 200 and again.data["id"] == first.data["id"]
    assert UsageCounter.objects.get(candidate=candidate, meter="answer_pack").used == 1


def test_nothing_written_is_refunded(paired, ai_user, plans, fake_llm):
    # No confirmed facts: the writer has nothing to ground an answer in.
    candidate = candidate_services.get_or_create_candidate(ai_user)
    response = ask(paired)
    settle()
    row = PageAnswers.objects.get(pk=response.data["id"])
    assert row.status == "failed" and row.error_code == "nothing_written"
    counter = UsageCounter.objects.filter(candidate=candidate, meter="answer_pack").first()
    assert counter is None or counter.used == 0
    assert not fake_llm.calls(write.WRITE_PURPOSE)


def test_no_allowance_left_says_so_before_any_work(paired, candidate, monkeypatch):
    from apps.billing import services as billing

    real = billing.entitlements

    def exhausted(c):
        result = real(c)
        result["meters"]["answer_pack"] = {"limit": 1, "used": 1, "remaining": 0}
        return result

    monkeypatch.setattr(billing, "entitlements", exhausted)
    response = ask(paired)
    assert response.status_code == 402
    assert not PageAnswers.objects.exists()


def test_another_candidates_answers_are_not_found(paired, candidate, fake_llm, django_user_model):
    fake_llm.script(write.WRITE_PURPOSE, answer_for(candidate))
    mine = ask(paired).data["id"]
    other = django_user_model.objects.create_user(email="other@example.com", password="pass-word-1234")
    client = APIClient()
    client.force_authenticate(other)
    code = client.post(f"{BASE}/me/extension/pairing-code/").data["code"]
    token = APIClient().post(f"{BASE}/extension/pair/", {"code": code}, format="json").data["token"]
    theirs = APIClient()
    theirs.credentials(HTTP_AUTHORIZATION=f"Extension {token}")
    assert theirs.get(f"{BASE}/extension/write/{mine}/").status_code == 404


# --- Scam signs --------------------------------------------------------------------------------


def test_scam_signs_come_from_the_pages_own_words(paired):
    text = "Guaranteed visa! Pay a processing fee of £300 to apply. Send your CV to jobs.uk@gmail.com"
    data = paired.post(f"{BASE}/extension/check-page/", {"url": PAGE, "text": text}, format="json").data
    assert data["checked"] is False and data["job"] is None
    assert "asks for a fee" in data["red_flags"]
    assert "promises a visa" in data["red_flags"]
    assert "uses a free email address for applications" in data["red_flags"]
    assert "hasn't checked this employer" in data["notice"]


def test_a_clean_page_has_no_signs(paired):
    data = paired.post(f"{BASE}/extension/check-page/", {"url": PAGE, "text": POSTING}, format="json").data
    assert data["red_flags"] == []


# --- The board ---------------------------------------------------------------------------------


def test_a_job_from_any_site_is_saved_to_the_board_once_then_marked_applied(paired, candidate):
    body = {"url": PAGE, "title": "Staff Nurse, Ward 7", "organisation": "Example Hospital"}
    saved = paired.post(f"{BASE}/extension/track/", body, format="json")
    assert saved.status_code == 201 and saved.data["state"] == "saved"
    again = paired.post(f"{BASE}/extension/track/", body, format="json")
    assert again.status_code == 200 and again.data["id"] == saved.data["id"]

    applied = paired.post(f"{BASE}/extension/track/", {**body, "applied": True}, format="json")
    assert applied.data["state"] == "applied"
    card = Application.objects.get()
    assert card.job is None and card.source_url == PAGE and card.applied_at is not None

    # The board shows where it came from.
    board = APIClient()
    board.force_authenticate(candidate.user)
    columns = board.get(f"{BASE}/me/applications/").data["columns"]
    [applied_column] = [column for column in columns if column["state"] == "applied"]
    assert [card["source_url"] for card in applied_column["cards"]] == [PAGE]


def test_a_token_without_the_board_scope_cannot_touch_the_board(paired, candidate):
    ExtensionToken.objects.update(scopes=["answerpacks:read", "forms:extract"])
    response = paired.post(f"{BASE}/extension/track/", {"url": PAGE}, format="json")
    assert response.status_code == 403
    assert not Application.objects.exists()


def test_the_new_endpoints_refuse_a_signed_in_session(ai_client):
    """Only an extension token opens them: a stolen session cookie or JWT doesn't."""
    assert ai_client.post(f"{BASE}/extension/track/", {"url": PAGE}, format="json").status_code in (401, 403)
    assert ai_client.post(f"{BASE}/extension/write/", {}, format="json").status_code in (401, 403)
