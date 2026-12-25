"""The help assistant: travel and Nasuru questions answered only from verified
pages, never sending people to outside helpers, and WhatsApp for a person."""

import pytest
from django.contrib.auth import get_user_model
from jobs_support import settle
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.guidance import help, help_content
from apps.guidance.models import HelpMessage, HelpTopic
from apps.rules.models import Route
from apps.sources.models import Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"

PAGE = (
    "You must have a job offer from an approved UK employer before you can apply. "
    "You must be paid at least £41,700 per year or the going rate for your job, whichever is higher. "
    "You'll usually get a decision within 3 weeks."
)


@pytest.fixture(autouse=True)
def help_topics(db):
    # Migration 0003 seeds these, but a transactional test elsewhere flushes the
    # tables, so in shuffled order they may be gone: seed them here explicitly.
    help_content.seed_topics(HelpTopic)


@pytest.fixture
def route(db):
    source = Source.objects.create(
        name="Skilled Worker visa",
        url="https://www.gov.uk/skilled-worker-visa",
        normalized_text=PAGE,
        content_hash="h1",
    )
    return Route.objects.create(
        code="gb-skilled-worker", country="GB", name="Skilled Worker visa", family="work", guide_source=source
    )


def send(client, message, **extra):
    return client.post(
        f"{BASE}/help/messages/", {"message": message, **extra}, format="json", HTTP_IDEMPOTENCY_KEY=message
    )


def conversation(client, response):
    settle()
    return client.get(f"{BASE}/help/conversations/{response.data['id']}/").data


def triage(fake_llm, topic, question="", routes=(), countries=()):
    fake_llm.script(
        help.TRIAGE_PURPOSE,
        {"topic": topic, "question": question, "routes": list(routes), "countries": list(countries)},
    )


def prompt_of(request) -> str:
    return " ".join(str(message.get("content", "")) for message in request.messages)


def claim(sentence, quote, page_id):
    return {"sentence": sentence, "source_id": str(page_id), "quote": quote}


@pytest.mark.parametrize(
    "message",
    [
        "talk to support",
        "Can I speak to a human please?",
        "customer care",
        "chat with someone on WhatsApp",
        "agent",
    ],
)
def test_asking_for_a_person_offers_whatsapp_at_once(ai_client, fake_llm, message):
    response = send(ai_client, message)
    assert response.status_code == 200 and response.data["answering"] is False
    reply = response.data["messages"][-1]
    assert reply["kind"] == "human" and reply["offer_support"] is True
    assert "WhatsApp" in reply["text"]
    assert fake_llm.calls() == []  # no model needed to hand over to a person


def test_travel_questions_are_answered_only_from_the_official_pages(ai_client, fake_llm, route):
    source = route.guide_source
    triage(
        fake_llm,
        "travel",
        "What salary do I need for the UK Skilled Worker visa?",
        routes=["gb-skilled-worker"],
    )
    fake_llm.script(
        help.ANSWER_PURPOSE,
        {
            "answerable": True,
            "claims": [
                claim(
                    "You must usually be paid at least £41,700 a year, or the going rate if higher.",
                    "You must be paid at least £41,700 per year or the going rate for your job",
                    source.pk,
                )
            ],
        },
    )
    fake_llm.script(help.JUDGE_PURPOSE, {"unsupported": []})

    started = send(ai_client, "how much do i need to earn?", route="gb-skilled-worker")
    assert started.status_code == 202 and started.data["answering"] is True
    data = conversation(ai_client, started)

    reply = data["messages"][-1]
    assert reply["kind"] == "answer" and reply["offer_support"] is False
    assert "£41,700" in reply["text"]
    assert reply["citations"][0]["url"] == "https://www.gov.uk/skilled-worker-visa"
    answer_prompt = prompt_of(fake_llm.calls(help.ANSWER_PURPOSE)[0])
    assert PAGE[:40] in str(answer_prompt)
    assert "Page route: gb-skilled-worker" in prompt_of(fake_llm.calls(help.TRIAGE_PURPOSE)[0])


def test_it_never_sends_people_to_outside_helpers(ai_client, fake_llm, route):
    source = route.guide_source
    triage(fake_llm, "travel", "Do I need a job offer?", routes=["gb-skilled-worker"])
    answer = {
        "answerable": True,
        "claims": [
            claim(
                "You need a job offer from an approved UK employer first.",
                "You must have a job offer from an approved UK employer",
                source.pk,
            ),
            claim(
                "You may want to consult an immigration lawyer.",
                "You'll usually get a decision within 3 weeks",
                source.pk,
            ),
        ],
    }
    fake_llm.script(help.ANSWER_PURPOSE, answer, answer)
    fake_llm.script(help.JUDGE_PURPOSE, {"unsupported": []}, {"unsupported": []})

    data = conversation(ai_client, send(ai_client, "Do I need a job offer?"))
    reply = data["messages"][-1]
    assert reply["kind"] == "answer"
    assert reply["text"] == "You need a job offer from an approved UK employer first."
    assert "lawyer" not in reply["text"]


@pytest.mark.parametrize(
    ("sentence", "kept"),
    [
        ("Speak to an immigration adviser before applying.", False),
        ("You should seek advice from a solicitor.", False),
        ("Use a visa agent to book your appointment.", False),
        ("Apply online through the Consular Services Portal.", True),
        ("The Federal Employment Agency must approve the training place.", True),
        ("Nasuru Agency is a sister company of Nasuru AI.", True),
    ],
)
def test_the_outside_help_filter(sentence, kept):
    assert help.keeps_help_inside(sentence) is kept


def test_off_topic_questions_are_declined_with_the_support_offer(ai_client, fake_llm):
    triage(fake_llm, "off_topic")
    data = conversation(ai_client, send(ai_client, "Write me a poem about football"))
    reply = data["messages"][-1]
    assert reply["kind"] == "off_topic" and reply["offer_support"] is True
    assert fake_llm.calls(help.ANSWER_PURPOSE) == []


def test_unanswerable_questions_offer_whatsapp_instead_of_guessing(ai_client, fake_llm, route):
    triage(fake_llm, "travel", "Can I bring my parents?", routes=["gb-skilled-worker"])
    fake_llm.script(help.ANSWER_PURPOSE, {"answerable": False})
    data = conversation(ai_client, send(ai_client, "Can I bring my parents?"))
    reply = data["messages"][-1]
    assert reply["kind"] == "not_found" and reply["offer_support"] is True
    assert reply["text"] == help.NOT_FOUND


def test_nasuru_questions_read_only_nasuru_help(ai_client, fake_llm, route, settings):
    settings.SUPPORT_HOURS = "Monday to Saturday, 8am to 5pm (West Africa Time)"
    triage(fake_llm, "nasuru", "When is Nasuru support open?")
    fake_llm.script(
        help.ANSWER_PURPOSE,
        {
            "answerable": True,
            "claims": [
                claim(
                    "Support is open Monday to Saturday, 8am to 5pm West Africa Time.",
                    "Support hours are Monday to Saturday, 8am to 5pm (West Africa Time)",
                    "help:support",
                )
            ],
        },
    )
    fake_llm.script(help.JUDGE_PURPOSE, {"unsupported": []})
    data = conversation(ai_client, send(ai_client, "When are you open?"))
    reply = data["messages"][-1]
    assert reply["kind"] == "answer" and reply["citations"][0]["name"] == "Contact Nasuru support"
    prompt = prompt_of(fake_llm.calls(help.ANSWER_PURPOSE)[0])
    assert PAGE[:40] not in prompt  # no official pages for a question about the app
    assert "What Nasuru AI does" in prompt  # the seeded help topics are there


def test_without_a_named_route_it_reads_the_chosen_destination(ai_client, ai_user, fake_llm, route):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    triage(fake_llm, "travel", "How long does a decision take?")
    fake_llm.script(help.ANSWER_PURPOSE, {"answerable": False})
    conversation(ai_client, send(ai_client, "How long does a decision take?"))
    assert PAGE[:40] in prompt_of(fake_llm.calls(help.ANSWER_PURPOSE)[0])


def test_follow_ups_carry_the_conversation(ai_client, fake_llm, route):
    triage(fake_llm, "greeting")
    first = conversation(ai_client, send(ai_client, "hello"))
    assert first["messages"][-1]["kind"] == "greeting"

    triage(fake_llm, "travel", "Does the UK Skilled Worker visa need a job offer?")
    fake_llm.script(help.ANSWER_PURPOSE, {"answerable": False})
    second = conversation(ai_client, send(ai_client, "does it need a job offer?", conversation=first["id"]))
    assert [m["role"] for m in second["messages"]] == ["user", "assistant", "user", "assistant"]
    triage_prompt = prompt_of(fake_llm.calls(help.TRIAGE_PURPOSE)[-1])
    assert "user: hello" in triage_prompt and "does it need a job offer?" in triage_prompt


def test_one_question_at_a_time_and_only_your_own_conversation(ai_client, fake_llm, route):
    triage(fake_llm, "off_topic")
    started = send(ai_client, "first question")
    busy = send(ai_client, "second question", conversation=started.data["id"])
    assert busy.status_code == 400

    stranger = APIClient()
    # force_authenticate needs no password; an unusable one keeps scanners quiet.
    stranger.force_authenticate(get_user_model().objects.create_user(email="x@example.com"))
    assert stranger.get(f"{BASE}/help/conversations/{started.data['id']}/").status_code == 404
    assert send(stranger, "hello there", conversation=started.data["id"]).status_code == 400


def test_a_failed_answer_says_so_and_offers_support(ai_client, fake_llm):
    from apps.core.llm import LlmPermanentError

    fake_llm.script(help.TRIAGE_PURPOSE, LlmPermanentError("down"))
    data = conversation(ai_client, send(ai_client, "What is proof of funds?"))
    reply = data["messages"][-1]
    assert reply["kind"] == "failed" and reply["offer_support"] is True
    assert HelpMessage.objects.filter(kind="answering").count() == 0


def test_help_pages_are_seeded_and_live():
    HelpTopic.objects.filter(slug="job-scams").update(title="Edited by staff")
    help_content.seed_topics(HelpTopic)  # idempotent, and never overwrites an edit
    assert HelpTopic.objects.get(slug="job-scams").title == "Edited by staff"
    assert sorted(HelpTopic.objects.values_list("slug", flat=True)) == sorted(
        t["slug"] for t in help_content.DEFAULT_TOPICS
    )
    pages = {page.pk: page for page in help_content.help_pages()}
    assert "+234 812 934 1700" in pages["help:support"].normalized_text
    assert "/ai/documents" in pages["help:app-map"].normalized_text
    assert "sister company" in pages["help:agency"].normalized_text


def test_a_reply_whose_task_died_stops_answering_and_frees_the_chat(ai_client, fake_llm):
    """The worker was lost mid-answer: the task is dead but the placeholder never
    got a reply. Reading the chat turns it into the failure message, and the
    next question is accepted, instead of "answering" for ever."""
    from apps.taskq.models import TaskRun

    started = send(ai_client, "What is proof of funds?")
    placeholder = HelpMessage.objects.get(kind="answering")
    TaskRun.objects.filter(pk=placeholder.task_id).update(state=TaskRun.State.DEAD)

    data = ai_client.get(f"{BASE}/help/conversations/{started.data['id']}/").data
    assert data["answering"] is False
    assert data["messages"][-1]["kind"] == "failed" and data["messages"][-1]["text"] == help.FAILED

    again = send(ai_client, "And how much is it?", conversation=started.data["id"])
    assert again.status_code == 202


def test_a_reply_waiting_too_long_is_given_up_on(ai_client, fake_llm):
    from datetime import timedelta

    from django.utils import timezone

    from apps.guidance import services

    started = send(ai_client, "What is proof of funds?")
    long_ago = timezone.now() - services.HELP_REPLY_GIVE_UP - timedelta(minutes=1)
    for kind, offset in (("question", 0), ("answering", 1)):
        HelpMessage.objects.filter(kind=kind).update(created_at=long_ago + timedelta(seconds=offset))
    data = ai_client.get(f"{BASE}/help/conversations/{started.data['id']}/").data
    assert data["answering"] is False and data["messages"][-1]["kind"] == "failed"


def test_a_reply_still_being_worked_on_is_left_alone(ai_client, fake_llm):
    started = send(ai_client, "What is proof of funds?")
    data = ai_client.get(f"{BASE}/help/conversations/{started.data['id']}/").data
    assert data["answering"] is True
