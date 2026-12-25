"""apps.guidance — grounded route Q&A with verified quotes, route checklists,
fees in naira, credentials and arrival (M5-2, M5-8, M5-10–M5-12)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from jobs_support import settle

from apps.candidates import services as candidate_services
from apps.guidance import ask
from apps.guidance.models import ArrivalItem, ChecklistItem, CredentialGuide, GuideAnswer, PortalFee
from apps.rules.models import EligibilityResult, Route, RuleVersion
from apps.sources.models import FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"
PAGE = (
    "Skilled Worker visa. You must have a job offer from an approved UK employer before you apply. "
    "You must usually be paid at least £41,700 per year. You can apply up to 3 months before your start date."
)


@pytest.fixture
def route(make_staff):
    source = Source.objects.create(
        name="Skilled Worker visa",
        url="https://www.gov.uk/skilled-worker-visa",
        normalized_text=PAGE,
        content_hash="h1",
    )
    route = Route.objects.create(
        code="gb-skilled-worker", country="GB", name="Skilled Worker visa", family="work", guide_source=source
    )
    approver = make_staff("approver@nasuru.com", can_research=True)
    for key, description, gap in (
        ("offer", "A job offer from a licensed sponsor", "Get a job offer."),
        ("english", "English at B1", "Prove English at B1."),
    ):
        RuleVersion.objects.create(
            route=route,
            key=key,
            description=description,
            logic={"==": [1, 1]},
            gap_text=gap,
            status="published",
            effective_from=date(2025, 1, 1),
            source=source,
            drafted_by=approver,
            approved_by=approver,
        )
    return route


def claim(sentence, quote, source):
    return {"sentence": sentence, "source_id": str(source.pk), "quote": quote}


def ask_api(client, question="When can I apply for the Skilled Worker visa?"):
    return client.post(
        f"{BASE}/guide/ask/", {"route": "gb-skilled-worker", "question": question}, format="json"
    )


# --- Grounded Q&A -----------------------------------------------------------------------------


def test_an_answer_carries_quotes_that_are_really_on_the_page(ai_client, route, fake_llm):
    source = route.guide_source
    fake_llm.script(
        ask.PURPOSE,
        {
            "answerable": True,
            "answer": "…",
            "claims": [
                claim(
                    "You can apply up to 3 months before your job starts.",
                    "You can apply up to 3 months before your start date.",
                    source,
                )
            ],
        },
    )
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": []})
    started = ask_api(ai_client)
    assert started.status_code == 202 and started.data["disclaimer"]
    settle()
    data = ai_client.get(f"{BASE}/guide/answers/{started.data['id']}/").data
    assert (
        data["status"] == "answered"
        and data["answer"] == "You can apply up to 3 months before your job starts."
    )
    assert (
        data["citations"][0]["url"] == "https://www.gov.uk/skilled-worker-visa" and data["partial"] is False
    )


def test_a_quote_not_on_the_page_never_reaches_the_candidate(ai_client, route, fake_llm):
    source = route.guide_source
    invented = {
        "answerable": True,
        "claims": [
            claim(
                "Nigerians are exempt from the salary rule.",
                "Nigerian nationals are exempt from the salary threshold.",
                source,
            )
        ],
    }
    fake_llm.script(ask.PURPOSE, invented, invented)
    started = ask_api(ai_client, "Are Nigerians exempt from the salary rule?")
    settle()
    data = ai_client.get(f"{BASE}/guide/answers/{started.data['id']}/").data
    assert (data["status"], data["answer"], data["citations"]) == ("not_in_sources", "", [])
    assert len(fake_llm.calls(ask.PURPOSE)) == 2  # one retry with the problem, then refused


def test_a_real_but_unrelated_quote_does_not_validate_a_claim(ai_client, route, fake_llm):
    source = route.guide_source
    unsupported = {
        "answerable": True,
        "claims": [
            claim(
                "The visa application costs £500.",
                "You must have a job offer from an approved UK employer before you apply.",
                source,
            )
        ],
    }
    fake_llm.script(ask.PURPOSE, unsupported, unsupported)
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": [0]}, {"unsupported": [0]})

    started = ask_api(ai_client, "How much does the application cost?")
    settle()
    data = ai_client.get(f"{BASE}/guide/answers/{started.data['id']}/").data

    assert (data["status"], data["answer"], data["citations"]) == ("not_in_sources", "", [])
    assert len(fake_llm.calls(ask.PURPOSE)) == 2
    assert len(fake_llm.calls(ask.GROUNDING_PURPOSE)) == 2


def test_only_the_verified_sentences_are_kept_and_the_answer_says_so(ai_client, route, fake_llm):
    source = route.guide_source
    mixed = {
        "answerable": True,
        "claims": [
            claim(
                "You need a job offer first.",
                "You must have a job offer from an approved UK employer",
                source,
            ),
            claim("It takes two weeks.", "Decisions take two weeks", source),
        ],
    }
    fake_llm.script(ask.PURPOSE, mixed, mixed)
    # verify() drops claim 1 (its quote isn't on the page), so the judge only
    # ever sees the one surviving, supported claim — nothing unsupported.
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": []}, {"unsupported": []})
    started = ask_api(ai_client, "What do I need before applying?")
    settle()
    data = ai_client.get(f"{BASE}/guide/answers/{started.data['id']}/").data
    assert data["answer"] == "You need a job offer first." and data["partial"] is True


def test_the_verbatim_check_sees_through_the_pages_typography(route):
    """A quote is kept when only its typography differs from the page — the model
    copies the words but straightens a curly quote, an en dash, a non-breaking
    space — yet a quote with a word the page doesn't have is still dropped."""
    source = route.guide_source
    source.normalized_text = "Examples include “Master craftsman” training – a tertiary qualification."
    source.save(update_fields=["normalized_text"])

    faithful = ask.Answer(
        answerable=True,
        claims=[
            ask.Claim(
                sentence="Master craftsman training counts.",
                source_id=str(source.pk),
                quote='Examples include "Master craftsman" training - a tertiary qualification.',
            )
        ],
    )
    kept, problems = ask.verify(faithful, [source])
    assert len(kept) == 1 and not problems

    invented = ask.Answer(
        answerable=True,
        claims=[
            ask.Claim(
                sentence="…",
                source_id=str(source.pk),
                quote='Examples include "Master craftsman" apprenticeship training.',
            )
        ],
    )
    kept, problems = ask.verify(invented, [source])
    assert kept == [] and problems


def test_reference_sources_widen_the_corpus_once_they_have_text(route):
    """A route's reference pages (the detail pages its guide links out to) join
    the Q&A corpus — but only once the change-watch has fetched them, so a
    freshly-linked, not-yet-fetched page never empties into a blank quote."""
    fetched = Source.objects.create(
        name="Family reunification",
        url="https://www.example.gov/family",
        normalized_text="Family members of an EU Blue Card holder may take up any employment in Germany.",
        content_hash="fr1",
    )
    not_fetched_yet = Source.objects.create(
        name="Recognition portal", url="https://www.example.gov/recognition", content_hash=""
    )
    route.reference_sources.add(fetched, not_fetched_yet)

    names = {s.name for s in ask.sources_for(route)}
    assert "Family reunification" in names
    assert "Recognition portal" not in names


def test_the_same_question_is_answered_once_until_the_page_changes(ai_client, route, fake_llm):
    source = route.guide_source
    good = {
        "answerable": True,
        "claims": [
            claim("Apply up to 3 months ahead.", "apply up to 3 months before your start date", source)
        ],
    }
    fake_llm.script(ask.PURPOSE, good, good)
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": []}, {"unsupported": []})
    first = ask_api(ai_client, "When can I apply?")
    settle()
    again = ask_api(ai_client, "when CAN i apply")
    assert (again.status_code, again.data["id"]) == (200, first.data["id"])
    assert GuideAnswer.objects.get().asked_count == 2 and len(fake_llm.calls(ask.PURPOSE)) == 1
    Source.objects.filter(pk=source.pk).update(content_hash="h2")
    fresh = ask_api(ai_client, "When can I apply?")
    assert fresh.status_code == 202 and fresh.data["id"] != first.data["id"]


def test_not_answerable_and_no_pages(ai_client, route, fake_llm):
    fake_llm.script(ask.PURPOSE, {"answerable": False})
    started = ask_api(ai_client, "What is the weather in Leeds?")
    settle()
    assert ai_client.get(f"{BASE}/guide/answers/{started.data['id']}/").data["status"] == "not_in_sources"
    Source.objects.update(normalized_text="")
    refused = ask_api(ai_client, "Anything at all about this route?")
    assert refused.status_code == 400 and "official pages" in refused.data["detail"]


# --- Checklists -------------------------------------------------------------------------------


def test_the_checklist_ticks_from_eligibility_and_the_vault(ai_client, ai_user, route):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    EligibilityResult.objects.create(
        candidate=candidate,
        route=route,
        status="eligible_if",
        profile_version=0,
        ruleset_version=1,
        computed_at=timezone.now(),
        trace=[{"key": "english", "outcome": "pass"}, {"key": "offer", "outcome": "unknown"}],
    )
    ChecklistItem.objects.create(
        route=route,
        key="tb",
        title="TB test certificate",
        document_kind="tb_certificate",
        source=route.guide_source,
        order=1,
    )
    before = ai_client.get(f"{BASE}/me/checklists/gb-skilled-worker/").data
    by_key = {item["key"]: item for item in before["items"]}
    assert by_key["english"]["status"] == "done" and by_key["offer"]["status"] == "unknown"
    assert by_key["tb"]["status"] == "todo" and by_key["offer"]["detail"] == "Get a job offer."
    # Document items are tagged so the documents page can separate them from the
    # rule/eligibility "actions"; a rule item carries no document kind.
    assert by_key["tb"]["document_kind"] == "tb_certificate" and by_key["tb"]["document"] is None
    assert by_key["english"]["document_kind"] == "" and by_key["english"]["document"] is None
    ai_client.post(
        f"{BASE}/me/documents/",
        {"file": SimpleUploadedFile("tb.pdf", b"%PDF-1.4 tb"), "kind": "tb_certificate"},
        format="multipart",
    )
    after = ai_client.get(f"{BASE}/me/checklists/gb-skilled-worker/").data
    after_tb = {item["key"]: item for item in after["items"]}["tb"]
    assert after_tb["status"] == "done"
    # Done document items point at the file that satisfied them, so it can be
    # opened in an expanded preview.
    assert after_tb["document"] and after_tb["document"]["kind"] == "tb_certificate"
    assert after_tb["document"]["id"]
    assert (after["done"], after["total"]) == (2, 3)


# --- Fees, credentials, arrival ----------------------------------------------------------------


def test_portal_fees_in_naira_with_the_rate_and_what_to_pay_with(ai_client, route):
    source = route.guide_source
    PortalFee.objects.create(
        portal="uni-assist",
        country="DE",
        label="First application",
        amount=Decimal("75"),
        currency="EUR",
        card_notes="Naira Mastercards often fail; a dollar virtual card works.",
        source=source,
    )
    no_rate = ai_client.get(f"{BASE}/guide/fees/", {"country": "de"}).data["fees"][0]
    assert no_rate["naira"] is None
    FxRate.objects.create(source=source, base="EUR", rate=Decimal("1700"), as_of=date(2026, 9, 1))
    fee = ai_client.get(f"{BASE}/guide/fees/", {"country": "DE"}).data["fees"][0]
    assert (
        fee["naira"]["converted"] == "127500"
        and fee["naira"]["as_of"] == "2026-09-01"
        and "virtual card" in fee["card_notes"]
    )


def test_credential_guides_letters_and_tracked_requests(ai_client, ai_user, route):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    ai_user.first_name, ai_user.last_name = "Tunde", "Bakare"
    ai_user.save()
    candidate_services.add_fact(
        candidate,
        "education",
        {
            "qualification": "B.Sc. Computer Science",
            "level": "bachelor",
            "institution": "University of Lagos",
            "end": "2019",
        },
    )
    guide = CredentialGuide.objects.create(
        institution="University of Lagos",
        normalized_institution="university of lagos",
        source=route.guide_source,
        steps=["Apply at the Academic Records office", "Pay the transcript fee"],
        typical_days=30,
        letter_template="Dear Registrar, I, {name}, graduated with a {degree} in {year} (matric {matric}). Please send my transcript to {recipient}.",
    )
    search = lambda q: [g["institution"] for g in ai_client.get(f"{BASE}/guide/credentials/", {"q": q}).data]  # noqa: E731
    assert search("Lagos") == ["University of Lagos"]
    assert search("university of LAGOS") == ["University of Lagos"]
    assert search("Obafemi") == []
    letter = ai_client.get(f"{BASE}/guide/credentials/{guide.pk}/letter/", {"recipient": "WES"}).data[
        "letter"
    ]
    assert (
        "Tunde Bakare" in letter
        and "B.Sc. Computer Science in 2019" in letter
        and "[matric]" in letter
        and "WES" in letter
    )

    created = ai_client.post(
        f"{BASE}/me/credential-requests/",
        {"guide": str(guide.pk), "institution": "University of Lagos", "recipient": "WES"},
        format="json",
    ).data
    moved = ai_client.patch(
        f"{BASE}/me/credential-requests/{created['id']}/",
        {"version": 1, "status": "requested"},
        format="json",
    )
    assert moved.status_code == 200 and moved.data["version"] == 2
    stale = ai_client.patch(
        f"{BASE}/me/credential-requests/{created['id']}/", {"version": 1, "status": "paid"}, format="json"
    )
    assert stale.status_code == 409


def test_arrival_steps_for_the_city_with_due_dates_and_progress(ai_client, route):
    source = route.guide_source
    anmeldung = ArrivalItem.objects.create(
        country="DE",
        city="",
        category="registration",
        title="Register your address",
        due_within_days=14,
        source=source,
        order=1,
    )
    ArrivalItem.objects.create(
        country="DE",
        city="Berlin",
        category="housing",
        title="Deposit scams on flat sites",
        is_scam_warning=True,
        source=source,
        order=2,
    )
    ArrivalItem.objects.create(
        country="DE", city="Munich", category="other", title="Munich only", source=source
    )
    items = ai_client.get(
        f"{BASE}/guide/arrival/", {"country": "DE", "city": "berlin", "arrived_on": "2026-10-01"}
    ).data["items"]
    assert [i["title"] for i in items] == ["Register your address", "Deposit scams on flat sites"]
    assert items[0]["due_by"] == date(2026, 10, 15) and items[1]["scam_warning"] is True
    assert (
        ai_client.put(f"{BASE}/me/arrival/{anmeldung.pk}/", {"done": True}, format="json").status_code == 204
    )
    again = ai_client.get(f"{BASE}/guide/arrival/", {"country": "DE", "city": "Berlin"}).data["items"]
    assert again[0]["done_at"] is not None and again[1]["done_at"] is None


def test_guidance_data_is_edited_by_researchers(ai_client, researcher_client, route):
    assert ai_client.get(f"{BASE}/staff/portal-fees/").status_code == 403
    created = researcher_client.post(
        f"{BASE}/staff/credential-guides/",
        {
            "institution": "Obafemi Awolowo University",
            "steps": ["Apply online"],
            "source": str(route.guide_source.pk),
        },
        format="json",
    )
    assert created.status_code == 201
    assert (
        CredentialGuide.objects.get(pk=created.data["id"]).normalized_institution
        == "obafemi awolowo university"
    )
    assert (
        timezone.now() - timedelta(minutes=1) < CredentialGuide.objects.get(pk=created.data["id"]).verified_at
    )


# --- Shortened quotes and the retry -----------------------------------------------------------


@pytest.mark.parametrize(
    ("quote", "expected"),
    [
        # Each part is on the page, in order: a faithful shortened quote.
        ("You must have a job offer ... before you apply.", True),
        ("You must have a job offer […] before you apply.", True),
        ("You must have a job offer… You must usually be paid at least £41,700 per year.", True),
        # Parts out of order, a part not on the page, or a part too short to mean anything.
        ("You can apply up to 3 months ... You must have a job offer", False),
        ("You must have a job offer ... from any employer worldwide.", False),
        ("You must have a job offer from an approved ... UK", False),
    ],
)
def test_a_shortened_quote_counts_only_when_every_part_is_on_the_page_in_order(route, quote, expected):
    page = ask._normal(PAGE)
    assert ask.quoted_in(quote, page) is expected


def test_a_shortened_quote_passes_the_verbatim_check(route):
    source = route.guide_source
    shortened = ask.Answer(
        answerable=True,
        claims=[
            ask.Claim(
                sentence="You need a job offer before you apply.",
                source_id=str(source.pk),
                quote="You must have a job offer ... before you apply.",
            )
        ],
    )
    kept, problems = ask.verify(shortened, [source])
    assert len(kept) == 1 and not problems


def _first_try(source):
    return {
        "answerable": True,
        "claims": [
            claim(
                "You need a job offer before you apply.",
                "You must have a job offer from an approved UK employer before you apply.",
                source,
            ),
            claim("It costs £500.", "Fees are £500", source),
        ],
    }


def test_a_retry_that_gives_up_keeps_the_sentences_that_already_checked_out(route, fake_llm):
    source = route.guide_source
    fake_llm.script(ask.PURPOSE, _first_try(source), {"answerable": False, "claims": []})
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": []})

    result = ask.answer(route, "What do I need?", [source])

    assert result["status"] == "answered" and result["partial"] is True
    assert result["answer"] == "You need a job offer before you apply."


def test_a_retry_with_less_than_the_first_try_keeps_the_first_try(route, fake_llm):
    source = route.guide_source
    worse = {"answerable": True, "claims": [claim("It costs £500.", "Fees are £500 in total", source)]}
    fake_llm.script(ask.PURPOSE, _first_try(source), worse)
    fake_llm.script(ask.GROUNDING_PURPOSE, {"unsupported": []}, {"unsupported": []})

    result = ask.answer(route, "What do I need?", [source])

    assert result["status"] == "answered" and result["partial"] is True
    assert result["answer"] == "You need a job offer before you apply."


def test_an_answer_whose_task_died_is_asked_again(ai_client, route, fake_llm):
    from apps.taskq.models import TaskRun

    started = ask_api(ai_client)
    stuck = GuideAnswer.objects.get(pk=started.data["id"])
    TaskRun.objects.filter(pk=stuck.task_id).update(state=TaskRun.State.DEAD)

    polled = ai_client.get(f"{BASE}/guide/answers/{stuck.pk}/").data
    assert polled["status"] == "failed"  # whoever is polling stops waiting

    again = ask_api(ai_client)
    assert again.status_code == 202 and again.data["id"] != str(stuck.pk)
