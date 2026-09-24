"""apps.coaching — interview practice: questions from the job or a researcher
set, scores that are explained, retries, charging (M5-7, US-505)."""

import pytest
from django.core.management import call_command
from jobs_support import make_feed, make_posting, settle

from apps.billing.models import Plan, UsageCounter
from apps.candidates import services as candidate_services
from apps.coaching import services
from apps.coaching.models import QuestionSet, Session
from apps.jobs import services as job_services
from apps.jobs.models import Job
from apps.rules.models import Route
from apps.sources.models import Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me/coaching/sessions/"
ANSWER = (
    "At First Bank our branch reports were late every month. I was asked to fix that. I rebuilt the reporting in "
    "SQL and automated the refresh. As a result the reports went out two days earlier and errors fell by half."
)


@pytest.fixture(autouse=True)
def plans():
    call_command("seed_plans")
    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 0, "coaching_session": 2})


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.add_fact(
        candidate,
        "work",
        {"title": "Data Analyst", "employer": "First Bank", "start": "2019-01", "current": True},
    )
    return candidate


@pytest.fixture
def job():
    job_services.process_postings([make_posting(make_feed()).pk])
    settle()
    return Job.objects.get()


QUESTIONS = {
    "questions": [
        {"text": f"Question {i}?", "why_asked": "To see how you work.", "type": "behavioural"}
        for i in range(8)
    ]
}
GOOD = {
    "content": 5,
    "clarity": 4,
    "situation": True,
    "task": True,
    "action": True,
    "result": True,
    "feedback": "Clear and specific.",
    "improvements": ["Name the tool you used."],
}


def start(client, **body):
    response = client.post(BASE, body, format="json")
    assert response.status_code == 202, response.data
    settle()
    return client.get(f"{BASE}{response.data['id']}/").data


def answer(client, session, index=0, transcript=ANSWER, seconds=20):
    response = client.post(
        f"{BASE}{session['id']}/answers/",
        {"index": index, "transcript": transcript, "duration_seconds": seconds},
        format="json",
    )
    settle()
    return response


def test_a_job_interview_gets_questions_from_the_posting(ai_client, candidate, job, fake_llm):
    fake_llm.script(services.QUESTIONS_PURPOSE, QUESTIONS)
    session = start(ai_client, kind="job", job=str(job.pk))
    assert session["status"] == "ready" and len(session["questions"]) == 8
    assert "Data Analyst" in fake_llm.calls(services.QUESTIONS_PURPOSE)[0].messages[0]["content"]
    assert UsageCounter.objects.get(meter="coaching_session").used == 1


def test_an_answer_is_scored_with_its_working(ai_client, candidate, job, fake_llm):
    fake_llm.script(services.QUESTIONS_PURPOSE, QUESTIONS)
    fake_llm.script(services.SCORE_PURPOSE, GOOD)
    session = start(ai_client, kind="job", job=str(job.pk))
    assert answer(ai_client, session).status_code == 202
    attempt = ai_client.get(f"{BASE}{session['id']}/").data["attempts"][0]
    scores = attempt["scores"]
    words = len(ANSWER.split())
    assert scores["words_per_minute"] == round(words / (20 / 60))  # plain arithmetic, shown
    assert scores["structure"] == 5 and scores["star"] == {
        "situation": True,
        "task": True,
        "action": True,
        "result": True,
    }
    assert scores["overall"] == round((5 + 4 + scores["pace"] + 5) / 4, 1)
    assert attempt["feedback"] == "Clear and specific." and scores["improvements"] == [
        "Name the tool you used."
    ]
    prompt = fake_llm.calls(services.SCORE_PURPOSE)[0].messages[0]["content"]
    assert "First Bank" in prompt and "<transcript>" in prompt


def test_pace_is_arithmetic():
    assert services.pace(140, 60) == (5, 140.0)
    assert services.pace(100, 60)[0] == 4
    assert services.pace(40, 60)[0] == 2


def test_retries_are_kept_and_the_session_completes_on_the_latest(ai_client, candidate, job, fake_llm):
    two = {"questions": QUESTIONS["questions"][:2]}
    fake_llm.script(services.QUESTIONS_PURPOSE, two)
    weak = {**GOOD, "content": 2, "clarity": 2, "result": False}
    fake_llm.script(services.SCORE_PURPOSE, weak, GOOD, GOOD)
    session = start(ai_client, kind="job", job=str(job.pk))
    answer(ai_client, session, 0)
    answer(ai_client, session, 0)  # a second try at question 1
    assert ai_client.get(f"{BASE}{session['id']}/").data["status"] == "ready"
    answer(ai_client, session, 1)
    done = ai_client.get(f"{BASE}{session['id']}/").data
    assert [(a["index"], a["number"]) for a in done["attempts"]] == [(0, 1), (0, 2), (1, 1)]
    assert done["status"] == "complete" and done["summary"]["content"] == 5.0  # the latest tries count


def test_a_visa_interview_uses_the_researchers_questions_and_no_star(ai_client, candidate, fake_llm):
    source = Source.objects.create(name="Guide", url="https://example.gov/visa-interview")
    route = Route.objects.create(code="us-f1", country="US", name="F-1 student visa", family="study")
    QuestionSet.objects.create(
        kind="visa",
        country="US",
        route=route,
        title="F-1 interview",
        source=source,
        questions=[{"text": "Why this university?", "why_asked": "Genuine student test."}],
    )
    fake_llm.script(services.SCORE_PURPOSE, GOOD)
    session = start(ai_client, kind="visa", route="us-f1")
    assert session["questions"] == [{"text": "Why this university?", "why_asked": "Genuine student test."}]
    answer(ai_client, session)
    scores = ai_client.get(f"{BASE}{session['id']}/").data["attempts"][0]["scores"]
    assert "star" not in scores and "structure" not in scores


def test_no_questions_for_this_interview_is_refunded(ai_client, candidate):
    session = start(ai_client, kind="credibility")
    assert (session["status"], session["error_code"]) == ("failed", "no_questions")
    assert UsageCounter.objects.get(meter="coaching_session").used == 0


def test_the_plan_limit_is_enforced(ai_client, candidate, job, fake_llm):
    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 0, "coaching_session": 0})
    response = ai_client.post(BASE, {"kind": "job", "job": str(job.pk)}, format="json")
    assert response.status_code == 402


def test_answers_are_validated_and_private(ai_client, candidate, job, fake_llm, django_user_model):
    from rest_framework.test import APIClient

    fake_llm.script(services.QUESTIONS_PURPOSE, QUESTIONS)
    session = start(ai_client, kind="job", job=str(job.pk))
    assert answer(ai_client, session, index=99).status_code == 400
    assert answer(ai_client, session, transcript="um").status_code == 400
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}{session['id']}/").status_code == 404
    assert answer(other, session).status_code == 404
    assert Session.objects.get().attempts.count() == 0
