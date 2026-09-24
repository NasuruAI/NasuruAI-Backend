"""apps.answerpacks CVs and cover letters (M3-8, US-303): country formats, page
fitting, grounded summaries and letters, charging, privacy."""

import io
from datetime import date

import pytest
from django.core.management import call_command
from django.utils import timezone
from docx import Document
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.answerpacks import documents, write
from apps.answerpacks.models import GeneratedDocument
from apps.billing.models import Plan, UsageCounter
from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.core.llm import LlmPermanentError
from apps.jobs import services as job_services
from apps.jobs.models import Job

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me/generated-documents/"


@pytest.fixture(autouse=True)
def plans():
    call_command("seed_plans")
    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 3, "coaching_session": 0})


@pytest.fixture
def candidate(ai_user):
    ai_user.last_name = "Okafor"
    ai_user.save()
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate,
        "work",
        {
            "title": "Data Analyst",
            "employer": "First Bank",
            "start": "2019-01",
            "current": True,
            "duties": [
                "Prepared monthly board packs",
                "Built SQL reporting for branch performance",
                "Trained new staff",
            ],
            "skills": ["Excel"],
        },
    )
    candidate_services.add_fact(
        candidate,
        "education",
        {
            "qualification": "B.Sc. Statistics",
            "level": "bachelor",
            "institution": "University of Lagos",
            "end": "2016",
            "grade": "Second Class Upper",
        },
    )
    candidate_services.add_fact(candidate, "skill", {"name": "Python"})
    candidate_services.add_fact(candidate, "skill", {"name": "SQL"})
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "B1"})
    questionnaire = candidate_services.get_questionnaire(candidate)
    questionnaire.date_of_birth, questionnaire.nationality = date(1995, 2, 1), "NG"
    questionnaire.save()
    return candidate


@pytest.fixture
def job():
    job_services.process_postings(
        [make_posting(make_feed(), description_text="Own our SQL reporting and dashboards.").pk]
    )
    settle()
    return Job.objects.get()


def profile_answer(candidate, text="Data analyst with seven years in banking."):
    fact = str(candidate.facts.get(kind="work").pk)
    return {"answer": text, "claims": [{"sentence": text, "sources": [fact]}]}


def generate(client, **body):
    response = client.post(BASE, body, format="json")
    assert response.status_code in (200, 202), response.data
    settle()
    return client.get(f"{BASE}{response.data['id']}/").data


def stored(document_id, field):
    """The file decrypted, after checking it is encrypted at rest (the vault)."""
    document = GeneratedDocument.objects.get(pk=document_id)
    assert vault.is_encrypted(getattr(document, field))
    return vault.read(getattr(document, field), document.candidate)


# --- Formats ----------------------------------------------------------------------------------


def test_a_uk_cv_is_two_pages_at_most_without_personal_details(ai_client, candidate, fake_llm):
    fake_llm.script("answerpacks.cv_profile", profile_answer(candidate))
    doc = generate(ai_client, kind="cv", include_personal_details=True)
    assert (doc["status"], doc["country"], doc["format_title"]) == ("ready", "GB", "CV")
    assert doc["include_personal_details"] is False  # UK CVs never carry date of birth or nationality
    assert doc["content"]["personal"] == [] and doc["pages"] <= 2 and doc["over_length"] is False
    assert doc["content"]["summary"] == "Data analyst with seven years in banking."
    assert doc["pdf_url"] and doc["docx_url"]
    assert stored(doc["id"], "pdf").startswith(b"%PDF")
    text = "\n".join(p.text for p in Document(io.BytesIO(stored(doc["id"], "docx"))).paragraphs)
    assert "First Bank" in text and "Prepared monthly board packs" in text and "1995" not in text


def test_a_lebenslauf_is_tabular_german_and_carries_details_only_when_asked(ai_client, candidate):
    plain = generate(ai_client, kind="cv", country="DE")
    assert plain["format_title"] == "Lebenslauf" and plain["content"]["personal"] == []
    detailed = generate(ai_client, kind="cv", country="DE", include_personal_details=True)
    content = detailed["content"]
    assert content["tabular"] is True and content["headings"]["experience"] == "Berufserfahrung"
    assert ["Geburtsdatum", "01.02.1995"] in content["personal"]
    assert content["experience"][0]["dates"] == "01/2019 – heute"
    assert content["place_and_date"].endswith(timezone.localdate().strftime("%d.%m.%Y"))


def test_a_us_resume_is_fitted_to_one_page(ai_client, candidate):
    for n in range(6):
        candidate_services.add_fact(
            candidate,
            "work",
            {
                "title": f"Analyst {n}",
                "employer": f"Company {n}",
                "start": f"{2005 + n}-01",
                "end": f"{2006 + n}-01",
                "duties": [
                    f"Delivered a long and detailed piece of analysis number {i} for the business"
                    for i in range(10)
                ],
            },
        )
    doc = generate(ai_client, kind="cv", country="US")
    assert (doc["format_title"], doc["pages"], doc["over_length"]) == ("Résumé", 1, False)
    assert max(len(role["bullets"]) for role in doc["content"]["experience"]) < 10


def test_tailoring_only_reorders_the_candidates_own_words(ai_client, candidate, job):
    doc = generate(ai_client, kind="cv", job=str(job.pk))
    role = doc["content"]["experience"][0]
    assert role["bullets"][0] == "Built SQL reporting for branch performance"
    assert sorted(role["bullets"]) == sorted(
        ["Prepared monthly board packs", "Built SQL reporting for branch performance", "Trained new staff"]
    )
    assert doc["content"]["skills"][0] == "SQL"


def test_an_unverifiable_profile_is_flagged_not_hidden(ai_client, candidate, fake_llm):
    invented = {
        "answer": "Led 40 engineers at Google.",
        "claims": [{"sentence": "Led 40 engineers at Google.", "sources": ["x"]}],
    }
    fake_llm.script("answerpacks.cv_profile", invented, invented)
    doc = generate(ai_client, kind="cv")
    assert doc["flagged"] is True and "Check this" in doc["guidance"]
    prompt = fake_llm.calls("answerpacks.cv_profile")[0].messages[0]["content"]
    assert "chidinma@example.com" not in prompt


def test_a_cv_still_builds_when_the_model_fails(ai_client, candidate, fake_llm):
    fake_llm.script("answerpacks.cv_profile", LlmPermanentError("bad request"))
    doc = generate(ai_client, kind="cv")
    assert doc["status"] == "ready" and doc["content"]["summary"] == ""


# --- Cover letters ----------------------------------------------------------------------------


def test_a_cover_letter_needs_a_job(ai_client, candidate):
    response = ai_client.post(BASE, {"kind": "cover_letter"}, format="json")
    assert response.status_code == 400 and response.data["code"] == "job_required"


def test_a_cover_letter_for_a_job(ai_client, candidate, job, fake_llm):
    fact = str(candidate.facts.get(kind="work").pk)
    body = "I have analysed banking data since 2019.\n\nYour reporting work is why I am applying."
    first, second = write.sentences(body)
    fake_llm.script(
        "answerpacks.cover_letter",
        {
            "answer": body,
            "claims": [{"sentence": first, "sources": [fact]}, {"sentence": second, "sources": ["job"]}],
        },
    )
    doc = generate(ai_client, kind="cover_letter", job=str(job.pk))
    content = doc["content"]
    assert doc["status"] == "ready" and doc["pages"] == 1
    assert content["recipient"] == job.employer.name and content["subject"] == f"Application: {job.title}"
    assert content["paragraphs"] == [
        "I have analysed banking data since 2019.",
        "Your reporting work is why I am applying.",
    ]


def test_a_letter_that_cant_be_written_is_refunded(ai_client, candidate, job, fake_llm):
    fake_llm.script("answerpacks.cover_letter", LlmPermanentError("bad request"))
    doc = generate(ai_client, kind="cover_letter", job=str(job.pk))
    assert (doc["status"], doc["error_code"]) == ("failed", "not_written")
    assert UsageCounter.objects.get(meter="cv").used == 0


# --- Charging, reuse, privacy -----------------------------------------------------------------


def test_asking_again_is_the_same_document_charged_once(ai_client, candidate):
    first = ai_client.post(BASE, {"kind": "cv"}, format="json")
    again = ai_client.post(BASE, {"kind": "cv"}, format="json")
    assert (first.status_code, again.status_code, first.data["id"]) == (202, 200, again.data["id"])
    settle()
    assert UsageCounter.objects.get(meter="cv").used == 1


def test_a_plan_without_cvs_is_told_so(ai_client, candidate):
    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 0, "coaching_session": 0})
    response = ai_client.post(BASE, {"kind": "cv"}, format="json")
    assert response.status_code == 402 and response.data["code"] == "quota_exceeded"


def test_a_destination_or_country_is_needed(ai_user):
    client = APIClient()
    client.force_authenticate(ai_user)
    response = client.post(BASE, {"kind": "cv"}, format="json")
    assert response.status_code == 400 and response.data["code"] == "no_destination"


def test_documents_are_private_and_deletable(ai_client, candidate, django_user_model):
    doc = generate(ai_client, kind="cv")
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}{doc['id']}/").status_code == 404
    assert other.delete(f"{BASE}{doc['id']}/").status_code == 404
    assert len(ai_client.get(BASE).data) == 1
    path = GeneratedDocument.objects.get(pk=doc["id"]).pdf.path
    assert ai_client.delete(f"{BASE}{doc['id']}/").status_code == 204
    assert not GeneratedDocument.objects.exists()
    import os

    assert not os.path.exists(path)


def test_every_destination_has_a_format():
    from apps.candidates.models import DESTINATIONS

    assert set(DESTINATIONS) <= set(documents.FORMATS)
    assert documents.format_for("US").pages == 1 and documents.format_for("US").paper == "letter"
