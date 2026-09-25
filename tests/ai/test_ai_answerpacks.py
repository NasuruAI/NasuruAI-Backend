"""apps.answerpacks — reading forms, classifying fields, factual answers without
the model, grounded written answers, sensitive fields, charging and the API."""

import copy
import json
from pathlib import Path

import pytest
from django.core.management import call_command
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.answerpacks import classify, extract, write
from apps.answerpacks.models import Answer, AnswerPack, FormField, FormSchema
from apps.billing.models import Plan, UsageCounter
from apps.candidates import services as candidate_services
from apps.ingestion import http as ingest_http
from apps.jobs import services as job_services
from apps.jobs.models import Job

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"
FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "answerpacks" / "greenhouse_questions.json").read_text(
        encoding="utf-8"
    )
)
GH = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/{}"


@pytest.fixture
def ats(monkeypatch, settings):
    """The fake ATS: ``ats[url] = body`` or ``(status, body)``; calls recorded."""
    settings.INGESTION_RATE_LIMIT_ENABLED = False
    served = {}
    calls = []

    def get(url, params, headers, timeout):
        calls.append(url)
        entry = served.get(url, (404, None))
        status, body = entry if isinstance(entry, tuple) else (200, entry)
        return status, {}, copy.deepcopy(body)

    monkeypatch.setattr(ingest_http, "http_get_json", get)
    served["calls"] = calls
    return served


@pytest.fixture
def plans():
    call_command("seed_plans")


def make_job(ats, external_id="4012345", provider="greenhouse", **extra):
    feed = make_feed(provider, "acme", **({"params": {"what": "x"}} if provider == "adzuna" else {}))
    posting = make_posting(feed, external_id, **extra)
    if provider == "greenhouse":
        ats[GH.format(external_id)] = FIXTURE
    job_services.process_postings([posting.pk])
    settle()
    return Job.objects.get(sources__posting=posting)


@pytest.fixture
def job(ats, plans):
    return make_job(ats)


@pytest.fixture
def candidate(ai_user):
    ai_user.last_name, ai_user.phone = "Okafor", "+2348012345678"
    ai_user.save()
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.add_fact(
        candidate,
        "work",
        {
            "title": "Data Analyst",
            "employer": "First Bank",
            "start": "2019-01",
            "current": True,
            "skills": ["SQL"],
        },
    )
    candidate_services.add_fact(
        candidate,
        "education",
        {
            "qualification": "B.Sc. Statistics",
            "level": "bachelor",
            "institution": "University of Lagos",
            "field": "Statistics",
        },
    )
    candidate_services.add_fact(candidate, "skill", {"name": "SQL"})
    return candidate


def work_fact(candidate):
    return str(candidate.facts.get(kind="work").pk)


def good_answer(candidate, text=None):
    fact = work_fact(candidate)
    text = (
        text
        or "I have worked as a data analyst at First Bank since 2019. Acme's focus on data is why I am applying."
    )
    first, second = write.sentences(text)
    return {
        "answer": text,
        "claims": [{"sentence": first, "sources": [fact]}, {"sentence": second, "sources": ["job"]}],
    }


def build(client, job):
    response = client.post(f"{BASE}/jobs/{job.pk}/answer-pack/")
    assert response.status_code in (200, 202), response.data
    settle()
    return client.get(f"{BASE}/me/answer-packs/{response.data['id']}/").data


def rows(pack):
    return {row["field"]["label"]: row for section in pack["sections"] for row in section["answers"]}


# --- Classification and reading -------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "field_type", "category"),
    [
        (
            "Will you now or in the future require sponsorship for employment visa status?",
            "boolean",
            "sponsorship",
        ),
        ("Are you legally authorized to work in the United Kingdom?", "boolean", "sponsorship"),
        ("Have you ever been convicted of a criminal offence?", "boolean", "criminal"),
        ("What are your salary expectations?", "text", "salary"),
        ("When can you start?", "text", "notice"),
        ("Gender", "select", "equal_opportunities"),
        ("Resume/CV", "file", "file_upload"),
        ("Cover letter", "textarea", "free_text"),
        ("Why do you want to work here?", "textarea", "free_text"),
        ("LinkedIn Profile", "text", "contact"),
        ("First Name", "text", "personal"),
        ("Current Company", "text", "work_history"),
        ("Which university did you attend?", "text", "education"),
        ("Do you have experience with SQL?", "boolean", "eligibility"),
        ("How did you hear about us?", "text", "other"),
    ],
)
def test_fields_are_classified_with_sensitive_topics_first(label, field_type, category):
    assert classify.classify(label, "", field_type) == category


def test_a_greenhouse_form_is_read_in_full(job, ats):
    read = extract.read_form(job)
    assert (read.status, read.ats, read.note) == ("ready", "greenhouse", "")
    keys = [field["key"] for field in read.fields]
    assert "resume_text" not in keys and "question_1013" not in keys  # paste-your-CV twin and hidden fields
    by_key = {field["key"]: field for field in read.fields}
    assert by_key["question_1005"]["field_type"] == "boolean"
    assert by_key["email"]["field_type"] == "email"
    assert by_key["gender"]["section"] == "Equal opportunities"
    assert by_key["demographic_7001"]["category"] == "equal_opportunities"


def test_lever_and_ashby_get_their_standard_fields_and_an_honest_note(ats, plans):
    job = make_job(ats, "lev-1", provider="lever")
    read = extract.read_form(job)
    assert read.extractor == "lever-standard/1" and "extension" in read.note
    assert {field["category"] for field in read.fields} >= {"personal", "contact", "file_upload", "free_text"}


# --- A full pack ------------------------------------------------------------------------------


def test_every_field_gets_the_right_kind_of_answer(ai_client, candidate, job, fake_llm):
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate))
    pack = build(ai_client, job)
    assert pack["status"] == "ready" and pack["form"]["ats"] == "greenhouse"
    by_label = rows(pack)

    assert (by_label["First Name"]["value"], by_label["First Name"]["source"]) == ("Chidinma", "Account")
    assert by_label["Last Name"]["value"] == "Okafor"
    assert by_label["Email"]["value"] == "chidinma@example.com"
    assert by_label["Phone"]["value"] == "+2348012345678"
    assert by_label["Current Company"]["value"] == "First Bank"
    assert "Data Analyst at First Bank 2019–now" in by_label["Current Company"]["source"]
    assert by_label["How many years of experience do you have in data analysis?"]["value"].isdigit()
    assert by_label["Which university did you attend?"]["value"] == "University of Lagos"
    assert (
        by_label["Do you have experience with SQL?"]["value"],
        by_label["Do you have experience with SQL?"]["kind"],
    ) == ("Yes", "filled")
    assert by_label["Do you have experience with Kubernetes?"]["kind"] == "you_answer"  # never a guessed "No"
    assert by_label["LinkedIn Profile"]["kind"] == "missing"
    assert by_label["Resume/CV"]["kind"] == "upload"

    sponsorship = by_label["Will you now or in the future require sponsorship for employment visa status?"]
    assert (sponsorship["kind"], sponsorship["value"]) == ("you_answer", "")
    assert "truthfully" in sponsorship["guidance"] and "United Kingdom" in sponsorship["guidance"]
    for label in (
        "What are your salary expectations?",
        "What is your notice period?",
        "Have you ever been convicted of a criminal offence?",
        "Gender",
        "What are your pronouns?",
    ):
        assert by_label[label]["kind"] == "you_answer" and by_label[label]["value"] == "", label

    why = by_label["Why do you want to work at Acme?"]
    assert (why["kind"], why["flagged"], why["copyable"]) == ("written", False, True)
    assert why["value"].startswith("I have worked as a data analyst")
    assert [s["section"] for s in pack["sections"]] == ["Application", "Equal opportunities"]
    assert pack["counts"]["written"] == 1


def test_factual_answers_never_touch_the_model(ai_client, candidate, job, fake_llm):
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate))
    build(ai_client, job)
    assert len(fake_llm.calls(write.WRITE_PURPOSE)) == 1  # the one free-text field
    assert len(fake_llm.calls(write.JUDGE_PURPOSE)) == 1
    prompt = fake_llm.calls(write.WRITE_PURPOSE)[0].messages[0]["content"]
    assert "chidinma@example.com" not in prompt and "+2348012345678" not in prompt


# --- Grounding --------------------------------------------------------------------------------


def test_an_answer_citing_facts_that_dont_exist_is_rewritten_then_flagged(
    ai_client, candidate, job, fake_llm
):
    invented = {
        "answer": "I led a team of 20 engineers at Google.",
        "claims": [{"sentence": "I led a team of 20 engineers at Google.", "sources": ["made-up-id"]}],
    }
    fake_llm.script(write.WRITE_PURPOSE, invented, invented)
    why = rows(build(ai_client, job))["Why do you want to work at Acme?"]
    assert len(fake_llm.calls(write.WRITE_PURPOSE)) == 2
    assert why["flagged"] is True and "Cites facts that don't exist" in why["guidance"]


def test_the_judge_can_send_an_answer_back(ai_client, candidate, job, fake_llm):
    fake_llm.script(
        write.WRITE_PURPOSE,
        good_answer(candidate, "I have ten years of Python at First Bank. Acme uses data well."),
        good_answer(candidate),
    )
    fake_llm.script(
        write.JUDGE_PURPOSE,
        {"unsupported": ["I have ten years of Python at First Bank."]},
        {"unsupported": []},
    )
    why = rows(build(ai_client, job))["Why do you want to work at Acme?"]
    assert why["flagged"] is False and why["value"].startswith("I have worked as a data analyst")
    retry_prompt = fake_llm.calls(write.WRITE_PURPOSE)[1].messages[0]["content"]
    assert "Not supported by your profile" in retry_prompt


def test_structural_checks():
    written = write.Written(answer="One. Two.", claims=[{"sentence": "One.", "sources": ["a"]}])
    assert write.structural_problems(written, {"a"}, 100) == ["No source given for: “Two.”"]
    assert write.structural_problems(
        write.Written(answer="x" * 20, claims=[{"sentence": "x" * 20, "sources": ["a"]}]), {"a"}, 10
    )[0].startswith("It is 20 characters")
    assert write.structural_problems(write.Written(), {"a"}, 10) == ["The answer is empty."]


def test_without_a_model_written_fields_are_left_to_the_candidate(ai_client, candidate, job, settings):
    settings.AI_LLM_BACKEND, settings.ANTHROPIC_API_KEY = "anthropic", ""
    why = rows(build(ai_client, job))["Why do you want to work at Acme?"]
    assert why["kind"] == "you_answer" and "yourself" in why["guidance"]


# --- Sharing the form, charging ----------------------------------------------------------------


def test_many_candidates_on_one_job_share_one_form_read(job, ats, django_user_model, fake_llm):
    clients = []
    for n in range(3):
        client = APIClient()
        client.force_authenticate(
            django_user_model.objects.create_user(email=f"c{n}@example.com", password="pass-word-1234")
        )
        assert client.post(f"{BASE}/jobs/{job.pk}/answer-pack/").status_code == 202
        clients.append(client)
    ats["calls"].clear()
    settle()
    assert FormSchema.objects.filter(job=job).count() == 1
    assert ats["calls"].count(GH.format("4012345")) == 1
    assert set(AnswerPack.objects.values_list("status", flat=True)) == {"ready"}


def test_asking_again_is_the_same_pack_and_a_new_profile_is_a_free_rebuild(ai_client, candidate, job):
    first = ai_client.post(f"{BASE}/jobs/{job.pk}/answer-pack/")
    again = ai_client.post(f"{BASE}/jobs/{job.pk}/answer-pack/")
    assert (first.status_code, again.status_code, first.data["id"]) == (202, 200, again.data["id"])
    settle()
    candidate_services.add_fact(candidate, "skill", {"name": "Python"})
    rebuilt = ai_client.post(f"{BASE}/jobs/{job.pk}/answer-pack/")
    assert rebuilt.status_code == 202 and rebuilt.data["id"] != first.data["id"]
    settle()
    assert UsageCounter.objects.get(meter="answer_pack").used == 1


def test_the_quota_is_checked_early_and_enforced_in_the_build(ai_client, candidate, job, ats):
    Plan.objects.filter(code="free").update(limits={"answer_pack": 1, "cv": 0, "coaching_session": 0})
    second = make_job(ats, "4012346", title="Senior Data Analyst")
    third = make_job(ats, "4012347", title="Lead Data Analyst")
    assert ai_client.post(f"{BASE}/jobs/{job.pk}/answer-pack/").status_code == 202
    assert (
        ai_client.post(f"{BASE}/jobs/{second.pk}/answer-pack/").status_code == 202
    )  # both pass the early check
    settle()
    statuses = sorted(AnswerPack.objects.values_list("status", "error_code"))
    assert statuses == [("failed", "quota_exceeded"), ("ready", "")]
    refused = ai_client.post(f"{BASE}/jobs/{third.pk}/answer-pack/")
    assert refused.status_code == 402 and refused.data["code"] == "quota_exceeded"


def test_a_form_we_cant_read_fails_clearly_and_costs_nothing(ai_client, candidate, ats, plans):
    job = make_job(ats, "adz-1", provider="adzuna")
    pack = build(ai_client, job)
    assert (pack["status"], pack["error_code"]) == ("failed", "form_unsupported")
    assert "extension" in pack["error"]
    assert not UsageCounter.objects.filter(meter="answer_pack", used__gt=0).exists()


def test_a_closed_posting_is_a_failed_form(ai_client, candidate, job, ats):
    ats[GH.format("4012345")] = (404, None)
    pack = build(ai_client, job)
    assert (pack["status"], pack["error_code"]) == ("failed", "form_failed")


# --- Editing and privacy ----------------------------------------------------------------------


def test_answers_can_be_edited_within_the_field_limit(ai_client, candidate, job, django_user_model):
    pack = build(ai_client, job)
    company = rows(pack)["Current Company"]
    url = f"{BASE}/me/answer-packs/{pack['id']}/answers/{company['id']}/"
    edited = ai_client.patch(url, {"value": "First Bank of Nigeria"}, format="json")
    assert edited.status_code == 200 and (edited.data["value"], edited.data["edited"]) == (
        "First Bank of Nigeria",
        True,
    )
    assert ai_client.patch(url, {"value": "x" * 300}, format="json").status_code == 400
    upload = rows(pack)["Resume/CV"]
    assert (
        ai_client.patch(
            f"{BASE}/me/answer-packs/{pack['id']}/answers/{upload['id']}/", {"value": "x"}, format="json"
        ).status_code
        == 400
    )

    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}/me/answer-packs/{pack['id']}/").status_code == 404
    assert other.patch(url, {"value": "hijack"}, format="json").status_code == 404
    assert Answer.objects.get(pk=company["id"]).value == "First Bank of Nigeria"
    assert len(ai_client.get(f"{BASE}/me/answer-packs/").data) == 1


def test_hidden_jobs_cannot_get_a_pack(ai_client, candidate, job):
    Job.objects.filter(pk=job.pk).update(hidden_by_moderator=True)
    assert ai_client.post(f"{BASE}/jobs/{job.pk}/answer-pack/").status_code == 404


def test_schema_fields_keep_the_forms_order(job, ai_client, candidate):
    build(ai_client, job)
    orders = list(FormField.objects.values_list("order", flat=True))
    assert orders == sorted(orders) and len(orders) == 19


# --- The pack screen: sources, versions, Regenerate (web.md §8.1) ------------------------------


def test_written_answers_keep_each_sentences_sources_and_the_facts_behind_them(
    ai_client, candidate, job, fake_llm
):
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate))
    pack = build(ai_client, job)
    why = rows(pack)["Why do you want to work at Acme?"]
    fact = work_fact(candidate)
    assert why["claims"] == [
        {"sentence": "I have worked as a data analyst at First Bank since 2019.", "sources": [fact]},
        {"sentence": "Acme's focus on data is why I am applying.", "sources": ["job"]},
    ]
    assert why["fact_ids"] == [fact] and why["draft"] == why["value"] and why["previous"] == ""
    cited = {item["id"]: item for item in pack["facts"]}
    assert cited[fact]["kind"] == "work" and cited[fact]["data"]["employer"] == "First Bank"
    assert pack["progress"] is None


def test_an_edit_keeps_our_draft_and_going_back_to_it_is_not_an_edit(ai_client, candidate, job, fake_llm):
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate))
    pack = build(ai_client, job)
    why = rows(pack)["Why do you want to work at Acme?"]
    url = f"{BASE}/me/answer-packs/{pack['id']}/answers/{why['id']}/"
    mine = ai_client.patch(url, {"value": "My own words."}, format="json").data
    assert (mine["value"], mine["edited"], mine["draft"]) == ("My own words.", True, why["value"])
    back = ai_client.patch(url, {"value": why["draft"]}, format="json").data
    assert back["edited"] is False and back["value"] == why["value"]


def test_regenerate_keeps_what_it_replaces_and_is_capped(ai_client, candidate, job, fake_llm):
    second = good_answer(
        candidate,
        "I have been a data analyst at First Bank since 2019. Acme's data work is why I am applying.",
    )
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate), second)
    pack = build(ai_client, job)
    why = rows(pack)["Why do you want to work at Acme?"]
    url = f"{BASE}/me/answer-packs/{pack['id']}/answers/{why['id']}/regenerate/"
    started = ai_client.post(url)
    assert started.status_code == 202 and started.data["regenerating"] is True
    assert ai_client.post(url).status_code == 202  # asking again while it runs is the same rewrite
    settle()
    again = rows(ai_client.get(f"{BASE}/me/answer-packs/{pack['id']}/").data)[
        "Why do you want to work at Acme?"
    ]
    assert again["value"].startswith("I have been a data analyst") and again["previous"] == why["value"]
    assert (again["regenerating"], again["regenerations_left"], again["edited"]) == (False, 2, False)
    assert len(fake_llm.calls(write.WRITE_PURPOSE)) == 2

    Answer.objects.filter(pk=why["id"]).update(regenerations=Answer.MAX_REGENERATIONS)
    capped = ai_client.post(url)
    assert capped.status_code == 400 and capped.data["code"] == "cannot_regenerate"
    company = rows(pack)["Current Company"]
    not_written = ai_client.post(f"{BASE}/me/answer-packs/{pack['id']}/answers/{company['id']}/regenerate/")
    assert not_written.status_code == 400
    assert rows(pack)["Current Company"]["regenerations_left"] == 0


def test_a_regenerate_that_cant_write_leaves_the_answer_as_it_was(
    ai_client, candidate, job, fake_llm, settings
):
    fake_llm.script(write.WRITE_PURPOSE, good_answer(candidate))
    pack = build(ai_client, job)
    why = rows(pack)["Why do you want to work at Acme?"]
    settings.AI_LLM_BACKEND, settings.ANTHROPIC_API_KEY = "anthropic", ""
    ai_client.post(f"{BASE}/me/answer-packs/{pack['id']}/answers/{why['id']}/regenerate/")
    settle()
    after = Answer.objects.get(pk=why["id"])
    assert (after.value, after.task_id, after.regenerations, after.previous) == (why["value"], None, 0, "")


# --- A pack from a pasted link (web.md §8.2) ---------------------------------------------------


def test_a_link_to_a_job_we_list_gets_its_pack(ai_client, candidate, job):
    first = ai_client.post(f"{BASE}/me/answer-packs/from-url/", {"url": job.apply_url}, format="json")
    assert first.status_code == 202, first.data
    bare = job.apply_url.removeprefix("https://")
    again = ai_client.post(f"{BASE}/me/answer-packs/from-url/", {"url": bare}, format="json")
    assert again.status_code == 200 and again.data["id"] == first.data["id"]


@pytest.mark.parametrize(
    ("url", "code", "system"),
    [
        (
            "https://acme.wd3.myworkdayjobs.com/en-US/careers/job/Lagos/Analyst_R123",
            "needs_extension",
            "Workday",
        ),
        ("https://jobs.lever.co/other/0d1e", "not_listed", "Lever"),
        ("https://careers.example.com/jobs/42", "unknown_site", ""),
    ],
)
def test_a_link_we_cant_prepare_says_why_and_what_to_do(ai_client, candidate, job, url, code, system):
    response = ai_client.post(f"{BASE}/me/answer-packs/from-url/", {"url": url}, format="json")
    assert response.status_code == 400 and (response.data["code"], response.data["system"]) == (code, system)
    assert "extension" in response.data["detail"]
    assert not AnswerPack.objects.exists()


def test_a_link_to_a_hidden_job_or_not_a_link_is_refused(ai_client, candidate, job):
    Job.objects.filter(pk=job.pk).update(hidden_by_moderator=True)
    hidden = ai_client.post(f"{BASE}/me/answer-packs/from-url/", {"url": job.apply_url}, format="json")
    assert hidden.status_code == 400 and hidden.data["code"] == "failed_checks"
    assert (
        ai_client.post(f"{BASE}/me/answer-packs/from-url/", {"url": "not a link"}, format="json").status_code
        == 400
    )


def test_an_account_without_an_email_gets_a_missing_email_not_a_failed_pack(ai_client, candidate, job):
    candidate.user.email = None
    candidate.user.save(update_fields=["email"])
    pack = build(ai_client, job)
    assert pack["status"] == "ready"
    email = rows(pack)["Email"]
    assert (email["kind"], email["value"]) == ("missing", "")
