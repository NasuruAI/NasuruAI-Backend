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


def test_a_lebenslauf_can_be_written_in_german(ai_client, candidate, fake_llm):
    fake_llm.script(
        "answerpacks.cv_profile",
        profile_answer(candidate, "Datenanalystin mit Erfahrung im Bankwesen."),
    )
    # One translation per copied-across string, in the order they're collected:
    # role title, each duty, qualification, grade, skills, then languages.
    fake_llm.script(
        "answerpacks.translate",
        {
            "items": [
                "Datenanalyst",
                "Monatliche Vorstandsunterlagen erstellt",
                "SQL-Reporting für die Filialleistung aufgebaut",
                "Neue Mitarbeiter geschult",
                "B.Sc. Statistik",
                "Zweite Klasse Oberstufe",
                "Python",
                "SQL",
                "Excel",
                "Deutsch (B1)",
            ]
        },
    )
    doc = generate(ai_client, kind="cv", country="DE", in_local_language=True)
    content = doc["content"]
    assert doc["in_local_language"] is True
    assert content["summary"] == "Datenanalystin mit Erfahrung im Bankwesen."
    body = [
        content["experience"][0]["title"],
        *(b["text"] for b in content["experience"][0]["bullets"]),
        content["education"][0]["qualification"],
        *content["skills"],
        *content["languages"],
    ]
    assert "Monatliche Vorstandsunterlagen erstellt" in body
    assert fake_llm.calls("answerpacks.translate")
    # Headings were already German; proper nouns (the employer) are left as they are.
    assert content["headings"]["experience"] == "Berufserfahrung"
    assert content["experience"][0]["employer"] == "First Bank"


def test_the_language_toggle_is_ignored_for_english_formats(ai_client, candidate, fake_llm):
    fake_llm.script("answerpacks.cv_profile", profile_answer(candidate))
    doc = generate(ai_client, kind="cv", country="GB", in_local_language=True)
    assert doc["in_local_language"] is False  # GB CVs are English; nothing to translate
    assert not fake_llm.calls("answerpacks.translate")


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
    # Fitting only hides a bullet (never deletes it): every one is still there to bring back.
    assert max(len(role["bullets"]) for role in doc["content"]["experience"]) == 10
    assert max(sum(b["included"] for b in role["bullets"]) for role in doc["content"]["experience"]) < 10


def test_tailoring_only_reorders_the_candidates_own_words(ai_client, candidate, job):
    doc = generate(ai_client, kind="cv", job=str(job.pk))
    role = doc["content"]["experience"][0]
    assert role["bullets"][0]["text"] == "Built SQL reporting for branch performance"
    assert sorted(b["text"] for b in role["bullets"]) == sorted(
        ["Prepared monthly board packs", "Built SQL reporting for branch performance", "Trained new staff"]
    )
    assert all(b["included"] and not b["flagged"] and not b["tightening"] for b in role["bullets"])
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


# --- The CV studio editor (web.md §9, F10) ------------------------------------------------------


def tightened(text: str) -> dict:
    return {"answer": text, "claims": [{"sentence": text, "sources": ["original"]}]}


def role_bullets(doc: dict, role: int = 0) -> list[dict]:
    return doc["content"]["experience"][role]["bullets"]


def find_bullet(doc: dict, text: str, *, role: int = 0) -> dict:
    return next(b for b in role_bullets(doc, role) if b["text"] == text)


def work_fact(candidate) -> str:
    return str(candidate.facts.get(kind="work").pk)


def test_the_formats_endpoint_lists_every_destination_with_its_rules(ai_client, candidate):
    response = ai_client.get(f"{BASE}formats/")
    assert response.status_code == 200
    by_country = {row["country"]: row for row in response.data}
    assert by_country["GB"] == {
        "country": "GB",
        "country_name": "United Kingdom",
        "code": "gb",
        "title": "CV",
        "pages": 2,
        "paper": "A4",
        "language": "",
        "rules": ["No photo", "No date of birth or nationality"],
    }
    assert by_country["DE"]["language"] == "German"
    assert "Photo optional (off by default)" in by_country["DE"]["rules"]
    assert by_country["US"]["pages"] == 1 and by_country["US"]["paper"] == "letter"


def test_toggling_a_bullet_keeps_it_and_can_be_reversed(ai_client, candidate):
    doc = generate(ai_client, kind="cv")
    bullet = find_bullet(doc, "Built SQL reporting for branch performance")
    assert bullet["included"] is True
    url = f"{BASE}{doc['id']}/bullets/{bullet['id']}/toggle/"
    off = ai_client.post(url).data
    turned_off = find_bullet(off, "Built SQL reporting for branch performance")
    assert turned_off["included"] is False
    assert len(role_bullets(off)) == 3  # nothing was deleted, only hidden (A5)
    on = ai_client.post(url).data
    assert find_bullet(on, "Built SQL reporting for branch performance")["included"] is True
    assert ai_client.post(f"{BASE}{doc['id']}/bullets/nope/toggle/").status_code == 404


def test_reordering_a_roles_bullets(ai_client, candidate):
    doc = generate(ai_client, kind="cv")
    bullets = role_bullets(doc)
    order = [bullets[2]["id"], bullets[0]["id"], bullets[1]["id"]]
    reordered = ai_client.patch(f"{BASE}{doc['id']}/roles/0/bullets/", {"order": order}, format="json").data
    assert [b["id"] for b in role_bullets(reordered)] == order
    assert role_bullets(reordered)[0]["text"] == "Trained new staff"

    bad_set = ai_client.patch(
        f"{BASE}{doc['id']}/roles/0/bullets/", {"order": [bullets[0]["id"]]}, format="json"
    )
    assert bad_set.status_code == 400 and bad_set.data["code"] == "invalid_order"
    bad_role = ai_client.patch(f"{BASE}{doc['id']}/roles/9/bullets/", {"order": order}, format="json")
    assert bad_role.status_code == 400 and bad_role.data["code"] == "invalid_order"


def test_reordering_sections_and_only_a_cv_has_them(ai_client, candidate, job, fake_llm):
    doc = generate(ai_client, kind="cv")
    new_order = ["experience", "education", "summary", "skills", "certifications", "languages"]
    reordered = ai_client.patch(f"{BASE}{doc['id']}/sections/", {"order": new_order}, format="json").data
    assert reordered["content"]["section_order"] == new_order

    not_all = ai_client.patch(
        f"{BASE}{doc['id']}/sections/", {"order": new_order[:-1] + ["summary"]}, format="json"
    )
    assert not_all.status_code == 400 and not_all.data["code"] == "invalid_order"

    fake_llm.script(
        "answerpacks.cover_letter",
        {
            "answer": "I have analysed data since 2019.",
            "claims": [{"sentence": "I have analysed data since 2019.", "sources": [work_fact(candidate)]}],
        },
    )
    letter = generate(ai_client, kind="cover_letter", job=str(job.pk))
    on_a_letter = ai_client.patch(f"{BASE}{letter['id']}/sections/", {"order": new_order}, format="json")
    assert on_a_letter.status_code == 400 and on_a_letter.data["code"] == "invalid_order"


def test_editing_the_summary_clears_the_flag(ai_client, candidate, fake_llm):
    invented = tightened("Led 40 engineers at Google.")
    invented["claims"][0]["sources"] = ["x"]
    fake_llm.script("answerpacks.cv_profile", invented, invented)
    doc = generate(ai_client, kind="cv")
    assert doc["flagged"] is True

    edited = ai_client.patch(
        f"{BASE}{doc['id']}/text/", {"value": "My own summary, in my own words."}, format="json"
    ).data
    assert edited["flagged"] is False and edited["guidance"] == ""
    assert edited["content"]["summary"] == "My own summary, in my own words."


def test_editing_a_cover_letters_body(ai_client, candidate, job, fake_llm):
    fact = work_fact(candidate)
    fake_llm.script(
        "answerpacks.cover_letter",
        {
            "answer": "First.\n\nSecond.",
            "claims": [
                {"sentence": "First.", "sources": [fact]},
                {"sentence": "Second.", "sources": ["job"]},
            ],
        },
    )
    doc = generate(ai_client, kind="cover_letter", job=str(job.pk))
    edited = ai_client.patch(
        f"{BASE}{doc['id']}/text/",
        {"value": "New first paragraph.\n\nNew second paragraph."},
        format="json",
    ).data
    assert edited["content"]["paragraphs"] == ["New first paragraph.", "New second paragraph."]
    assert edited["flagged"] is False

    blank = ai_client.patch(f"{BASE}{doc['id']}/text/", {"value": "   "}, format="json")
    assert blank.status_code == 400 and blank.data["code"] == "document_not_editable"


def test_tightening_a_bullet_keeps_the_original_and_is_capped(ai_client, candidate, fake_llm):
    doc = generate(ai_client, kind="cv")
    original_text = "Built SQL reporting for branch performance"
    bullet = find_bullet(doc, original_text)
    url = f"{BASE}{doc['id']}/bullets/{bullet['id']}/tighten/"

    fake_llm.script("answerpacks.tighten_bullet", tightened("Built branch-performance SQL reports."))
    started = ai_client.post(url)
    assert started.status_code == 202
    assert ai_client.post(url).status_code == 202  # asking again while it runs is a no-op
    settle()

    after = ai_client.get(f"{BASE}{doc['id']}/").data
    tightened_bullet = next(b for b in role_bullets(after) if b["id"] == bullet["id"])
    assert tightened_bullet["text"] == "Built branch-performance SQL reports."
    assert (tightened_bullet["has_original"], tightened_bullet["tightening"]) == (True, False)
    assert tightened_bullet["tightenings_left"] == GeneratedDocument.MAX_TIGHTEN - 1

    restored = ai_client.post(f"{BASE}{doc['id']}/bullets/{bullet['id']}/restore/").data
    restored_bullet = next(b for b in role_bullets(restored) if b["id"] == bullet["id"])
    assert restored_bullet["text"] == original_text and restored_bullet["has_original"] is False

    for _ in range(GeneratedDocument.MAX_TIGHTEN - 1):
        fake_llm.script("answerpacks.tighten_bullet", tightened("Tightened again."))
        ai_client.post(url)
        settle()
    capped = ai_client.get(f"{BASE}{doc['id']}/").data
    assert next(b for b in role_bullets(capped) if b["id"] == bullet["id"])["tightenings_left"] == 0
    refused = ai_client.post(url)
    assert refused.status_code == 400 and refused.data["code"] == "document_not_editable"


def test_a_tighten_that_finds_nothing_leaves_the_bullet_unchanged(ai_client, candidate, fake_llm):
    fake_llm.script("answerpacks.tighten_bullet", LlmPermanentError("bad request"))
    doc = generate(ai_client, kind="cv")
    original_text = "Trained new staff"
    bullet = find_bullet(doc, original_text)
    ai_client.post(f"{BASE}{doc['id']}/bullets/{bullet['id']}/tighten/")
    settle()
    after = ai_client.get(f"{BASE}{doc['id']}/").data
    unchanged = next(b for b in role_bullets(after) if b["id"] == bullet["id"])
    assert (unchanged["text"], unchanged["has_original"], unchanged["tightening"]) == (
        original_text,
        False,
        False,
    )


def test_editor_actions_need_a_ready_document(ai_client, candidate):
    response = ai_client.post(BASE, {"kind": "cv"}, format="json")
    assert response.status_code == 202
    still_queued = ai_client.patch(
        f"{BASE}{response.data['id']}/text/", {"value": "Too soon."}, format="json"
    )
    assert still_queued.status_code == 400 and still_queued.data["code"] == "document_not_editable"


def test_editor_actions_are_private_to_their_owner(ai_client, candidate, django_user_model):
    doc = generate(ai_client, kind="cv")
    bullet = role_bullets(doc)[0]
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o2@example.com", password="pass-word-1234")
    )
    assert other.patch(f"{BASE}{doc['id']}/text/", {"value": "hijack"}, format="json").status_code == 404
    assert other.post(f"{BASE}{doc['id']}/bullets/{bullet['id']}/toggle/").status_code == 404
    assert (
        other.patch(
            f"{BASE}{doc['id']}/sections/", {"order": list(documents.SECTION_KEYS)}, format="json"
        ).status_code
        == 404
    )


def test_download_filenames_follow_name_kind_and_target(ai_client, candidate, job, fake_llm):
    cv = generate(ai_client, kind="cv")
    without_job = ai_client.get(f"{BASE}{cv['id']}/download/?as=pdf")
    assert 'filename="Chidinma-Okafor-CV-GB.pdf"' in without_job["Content-Disposition"]

    fake_llm.script(
        "answerpacks.cover_letter",
        {
            "answer": "I have analysed data since 2019.",
            "claims": [{"sentence": "I have analysed data since 2019.", "sources": [work_fact(candidate)]}],
        },
    )
    letter = generate(ai_client, kind="cover_letter", job=str(job.pk))
    with_job = ai_client.get(f"{BASE}{letter['id']}/download/?as=docx")
    employer = job.employer.name.replace(" ", "-")
    assert f'filename="Chidinma-Okafor-Cover-letter-{employer}.docx"' in with_job["Content-Disposition"]


def test_the_download_query_param_does_not_collide_with_drfs_own(ai_client, candidate):
    """``?format=`` is DRF's own renderer override; ours must be a different name."""
    cv = generate(ai_client, kind="cv")
    assert ai_client.get(f"{BASE}{cv['id']}/download/").status_code == 200  # defaults to pdf
    assert ai_client.get(f"{BASE}{cv['id']}/download/?as=docx").status_code == 200
    assert ai_client.get(f"{BASE}{cv['id']}/download/?as=exe").status_code == 400
