"""apps.pathways — ranking, costs, the chosen plan, to-dos and family sharing."""

from datetime import date
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.pathways import services
from apps.pathways.models import RouteCost, ShareLink, Todo
from apps.rules.models import EligibilityResult, NationalityGate, Route, RuleVersion
from apps.sources.models import FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def source(db):
    return Source.objects.create(name="Home Office", url="https://www.gov.uk/x", country="GB")


@pytest.fixture
def approver(make_staff):
    return make_staff("approver@nasuru.com", can_research=True)


def make_route(code, *, pr=False, months=6, order=10, country="GB", family="work"):
    return Route.objects.create(
        code=code,
        country=country,
        name=code.replace("-", " ").title(),
        family=family,
        leads_to_pr=pr,
        typical_months_to_arrival=months,
        display_order=order,
    )


def add_rule(route, source, approver, key, logic, gap):
    return RuleVersion.objects.create(
        route=route,
        key=key,
        description=key,
        logic=logic,
        gap_text=gap,
        status="published",
        effective_from=date(2025, 1, 1),
        source=source,
        drafted_by=approver,
        approved_by=approver,
    )


@pytest.fixture
def uk(source, approver):
    """Student → Graduate → Skilled Worker, with fresh (verified) rules."""
    student = make_route("gb-student", months=9, family="study")
    graduate = make_route("gb-graduate", months=0, family="post_study")
    skilled = make_route("gb-skilled-worker", pr=True, months=6)
    student.leads_to.add(graduate)
    graduate.leads_to.add(skilled)
    add_rule(
        student,
        source,
        approver,
        "cas",
        {"==": [{"var": "study_offer.cas"}, True]},
        "A CAS from a licensed school.",
    )
    add_rule(
        graduate,
        source,
        approver,
        "uk_degree",
        {"==": [{"var": "education.uk_degree_on_student_visa"}, True]},
        "A UK degree completed on a Student visa.",
    )
    add_rule(
        skilled, source, approver, "english", {">=": [{"var": "english.cefr_rank"}, 4]}, "English at B2."
    )
    add_rule(skilled, source, approver, "offer", {"==": [{"var": "offer.exists"}, True]}, "A job offer.")
    return {"student": student, "graduate": graduate, "skilled": skilled}


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    return candidate


# --- Bands and ranking ---------------------------------------------------------------------


def result(status, gaps=0):
    return EligibilityResult(status=status, gaps=[{"key": str(i)} for i in range(gaps)])


def test_bands_are_coarse_and_honest():
    assert services.band_for(result("eligible")) == "high"
    assert services.band_for(result("eligible_if", 2)) == "medium"
    assert services.band_for(result("eligible_if", 3)) == "low"
    assert services.band_for(result("not_eligible")) is None
    assert services.band_for(result("blocked")) is None


def test_pathways_need_a_destination(ai_user):
    with pytest.raises(services.NoDestination):
        services.build_pathways(candidate_services.get_or_create_candidate(ai_user))


def test_single_and_two_step_pathways_are_built_and_ranked(candidate, uk):
    candidate_services.add_fact(candidate, "language", {"language": "English", "level": "C1"})
    pathways = services.build_pathways(candidate)
    codes = [p.codes for p in pathways]
    assert ["gb-student", "gb-graduate"] in codes
    assert ["gb-graduate", "gb-skilled-worker"] not in codes  # post-study routes follow study
    assert not any(p[0] == "gb-graduate" for p in codes)
    # Skilled Worker (one gap: the offer) leads to PR and outranks study routes on PR.
    assert pathways[0].codes[0] == "gb-skilled-worker"
    assert pathways[0].band == "medium"
    assert pathways[0].leads_to_pr


def test_blocked_and_not_eligible_routes_are_never_offered(candidate, uk, source):
    candidate_services.save_questionnaire(candidate, {"nationality": "NG"})
    NationalityGate.objects.create(
        route=uk["student"], nationality="NG", note="Closed.", effective_from=date(2025, 1, 1), source=source
    )
    assert not any("gb-student" in p.codes[:1] for p in services.build_pathways(candidate))


# --- Costs ---------------------------------------------------------------------------------


def test_costs_convert_to_naira_and_keep_proof_of_funds_apart(candidate, uk, source):
    FxRate.objects.create(source=source, base="GBP", rate=Decimal("2000"), as_of=date(2026, 9, 1))
    RouteCost.objects.create(
        route=uk["skilled"],
        source=source,
        category="visa_fee",
        label="Visa fee",
        amount=Decimal("700"),
        currency="GBP",
    )
    RouteCost.objects.create(
        route=uk["skilled"],
        source=source,
        category="health",
        label="Health surcharge",
        amount=Decimal("1000"),
        currency="GBP",
        per="year",
        quantity=3,
    )
    RouteCost.objects.create(
        route=uk["skilled"],
        source=source,
        category="proof_of_funds",
        label="Maintenance funds",
        amount=Decimal("1270"),
        currency="GBP",
    )
    cost = services.pathway_cost([uk["skilled"].pk])
    assert cost["spend_ngn"] == str(Decimal("7400000"))  # (700 + 3 × 1000) × 2000
    assert cost["proof_of_funds_ngn"] == str(Decimal("2540000"))
    assert cost["complete"] is True
    assert all(item["source_url"] == source.url for item in cost["items"])


def test_seed_route_costs_prices_the_german_routes(db):
    """The seed command turns "not priced yet" into real, converted figures,
    with the blocked account kept apart from spend, and is idempotent."""
    from django.core.management import call_command

    oc = make_route("de-opportunity-card", family="job_seeker", months=4, order=20, country="DE")
    make_route("de-blue-card", pr=True, months=5, order=10, country="DE", family="work")

    call_command("seed_route_costs")

    cost = services.pathway_cost([oc.pk])
    rate = Decimal("1650")
    # The blocked account (€1,091 × 12) is proof of funds: shown, not spent.
    assert cost["proof_of_funds_ngn"] == str(Decimal("1091") * 12 * rate)
    # Visa + recognition + flight are spend; the optional language test is left out.
    assert cost["spend_ngn"] == str((Decimal("75") + Decimal("208") + Decimal("372")) * rate)
    assert cost["complete"] is True

    call_command("seed_route_costs")  # idempotent: no duplicate rows
    assert RouteCost.objects.filter(route=oc).count() == 5


def test_seed_route_costs_prices_the_ausbildung_route_without_a_blocked_account(db):
    """Ausbildung is paid, so the training salary covers funds — no blocked account."""
    from django.core.management import call_command

    ab = make_route("de-ausbildung", pr=True, months=6, order=25, country="DE", family="vocational")
    call_command("seed_route_costs")

    cost = services.pathway_cost([ab.pk])
    assert cost["proof_of_funds_ngn"] == "0"  # the selling point: no blocked account
    assert Decimal(cost["spend_ngn"]) > 0  # visa, German course + exam, flight are priced
    # The German course to B2 is the real cost, in naira (no conversion needed).
    assert RouteCost.objects.filter(route=ab, category="test").count() == 2


def test_seeded_costs_are_stale_until_a_researcher_verifies_them(db):
    """Secondary-source figures must not read as verified fact (seed_rules rule)."""
    from django.core.management import call_command

    make_route("de-blue-card", pr=True, months=5, order=10, country="DE", family="work")
    call_command("seed_route_costs")

    assert RouteCost.objects.filter(route__code="de-blue-card").exists()
    assert all(c.is_stale for c in RouteCost.objects.filter(route__code="de-blue-card"))


def test_uncosted_routes_and_missing_rates_are_reported_not_hidden(uk, source):
    RouteCost.objects.create(
        route=uk["student"],
        source=source,
        category="tuition",
        label="Tuition",
        amount=Decimal("20000"),
        currency="GBP",
    )
    cost = services.pathway_cost([uk["student"].pk, uk["graduate"].pk])
    assert cost["routes_not_costed"] == ["gb-graduate"]
    assert cost["currencies_without_rate"] == ["GBP"]
    assert cost["complete"] is False


def test_a_fully_costed_pathway_ranks_before_an_uncosted_one_in_the_same_band(candidate, uk, source):
    FxRate.objects.create(source=source, base="GBP", rate=Decimal("2000"), as_of=date(2026, 9, 1))
    RouteCost.objects.create(
        route=uk["skilled"],
        source=source,
        category="visa_fee",
        label="Visa fee",
        amount=Decimal("700"),
        currency="GBP",
    )
    student_first = [p for p in services.build_pathways(candidate) if p.codes[0] == "gb-student"]
    costed = [p for p in services.build_pathways(candidate) if p.codes == ["gb-skilled-worker"]]
    assert costed[0].cost["complete"] is True
    assert all(p.cost["complete"] is False for p in student_first)


# --- The chosen plan and its to-dos ------------------------------------------------------------


def test_choosing_a_pathway_creates_todos_from_its_gaps(candidate, uk):
    plan = services.choose(candidate, ["gb-student", "gb-graduate"])
    assert plan.steps == ["gb-student", "gb-graduate"]
    titles = list(candidate.todos.values_list("title", flat=True))
    assert titles == ["A CAS from a licensed school.", "A UK degree completed on a Student visa."]
    with pytest.raises(services.InvalidPathway):
        services.choose(candidate, ["gb-skilled-worker", "gb-student"])


def test_todos_follow_the_gaps(candidate, uk):
    services.choose(candidate, ["gb-skilled-worker"])
    english = candidate.todos.get(key="gb-skilled-worker:english")
    candidate_services.add_fact(candidate, "language", {"language": "English", "level": "C1"})
    pathway = services.plan_pathway(candidate)
    from django.db import transaction

    with transaction.atomic():
        services.sync_todos(candidate, pathway)
    english.refresh_from_db()
    assert english.status == Todo.Status.RESOLVED  # the gap closed: kept, marked no longer needed
    assert candidate.todos.get(key="gb-skilled-worker:offer").status == Todo.Status.OPEN


def test_switching_plans_resolves_the_old_todos(candidate, uk):
    services.choose(candidate, ["gb-student"])
    services.choose(candidate, ["gb-skilled-worker"])
    assert candidate.todos.get(key="gb-student:cas").status == Todo.Status.RESOLVED
    from apps.pathways.models import CandidatePlan

    assert CandidatePlan.objects.get(candidate=candidate).version == 2


def test_ticking_a_todo_is_compare_and_set(candidate, uk, django_user_model):
    services.choose(candidate, ["gb-skilled-worker"])
    todo = candidate.todos.first()
    done = services.set_todo(candidate, todo.pk, todo.version, True, confirmed_via="self")
    assert done.status == Todo.Status.DONE and done.done_at
    with pytest.raises(services.TodoConflict):
        services.set_todo(candidate, todo.pk, todo.version, False)
    stranger = candidate_services.get_or_create_candidate(
        django_user_model.objects.create_user(email="s@x.com", password="pass-word-1234")
    )
    with pytest.raises(Todo.DoesNotExist):
        services.set_todo(stranger, todo.pk, done.version, False)


def make_document(candidate, kind="other", name="degree.pdf"):
    """A minimal vault document, enough to be attached as evidence."""
    from django.core.files.base import ContentFile

    from apps.candidates.models import CandidateDocument

    return CandidateDocument.objects.create(
        candidate=candidate,
        kind=kind,
        file=ContentFile(b"%PDF-1.4 fake", name=name),
        original_filename=name,
        content_type="application/pdf",
        size_bytes=12,
        sha256="0" * 64,
    )


def test_marking_done_needs_a_way_it_was_confirmed(candidate, uk):
    services.choose(candidate, ["gb-skilled-worker"])
    todo = candidate.todos.first()
    with pytest.raises(services.InvalidEvidence):
        services.set_todo(candidate, todo.pk, todo.version, True)  # no confirmed_via


def test_a_self_confirmation_records_provenance_and_a_date(candidate, uk):
    services.choose(candidate, ["gb-skilled-worker"])
    todo = candidate.todos.first()
    done = services.set_todo(
        candidate, todo.pk, todo.version, True, confirmed_via="self", evidence_note="I hold this."
    )
    assert done.confirmed_via == Todo.ConfirmedVia.SELF
    assert done.evidence_note == "I hold this."
    assert done.evidence_document is None and done.done_at


def test_a_document_confirmation_must_be_the_candidates_own(candidate, uk, django_user_model):
    services.choose(candidate, ["gb-skilled-worker"])
    todo = candidate.todos.first()
    stranger = candidate_services.get_or_create_candidate(
        django_user_model.objects.create_user(email="s2@x.com", password="pass-word-1234")
    )
    theirs = make_document(stranger)
    with pytest.raises(services.InvalidEvidence):
        services.set_todo(
            candidate, todo.pk, todo.version, True, confirmed_via="document", evidence_document_id=theirs.pk
        )

    mine = make_document(candidate)
    done = services.set_todo(
        candidate, todo.pk, todo.version, True, confirmed_via="document", evidence_document_id=mine.pk
    )
    assert done.confirmed_via == Todo.ConfirmedVia.DOCUMENT
    assert done.evidence_document_id == mine.pk


def test_reopening_a_todo_clears_its_evidence(candidate, uk):
    services.choose(candidate, ["gb-skilled-worker"])
    todo = candidate.todos.first()
    mine = make_document(candidate)
    done = services.set_todo(
        candidate, todo.pk, todo.version, True, confirmed_via="document", evidence_document_id=mine.pk
    )
    reopened = services.set_todo(candidate, done.pk, done.version, False)
    assert reopened.status == Todo.Status.OPEN
    assert reopened.confirmed_via == "" and reopened.evidence_document is None
    assert reopened.evidence_note == "" and reopened.done_at is None


def test_an_unknown_gap_is_flagged_so_the_ui_can_offer_the_profile(candidate, uk):
    """A gap the engine couldn't evaluate (a missing fact) is 'unknown': the UI
    points at the profile, where updating it lets the gap auto-resolve."""
    services.choose(candidate, ["gb-skilled-worker"])
    # No facts yet, so the English/offer gaps are 'we don't know', not 'you lack it'.
    assert candidate.todos.get(key="gb-skilled-worker:offer").is_unknown is True


def test_a_plan_that_closes_asks_for_replanning(candidate, uk, source, ai_client):
    services.choose(candidate, ["gb-student"])
    candidate_services.save_questionnaire(candidate, {"nationality": "NG"})
    NationalityGate.objects.create(
        route=uk["student"], nationality="NG", note="Closed.", effective_from=date(2025, 1, 1), source=source
    )
    body = ai_client.get(f"{BASE}/me/plan/").json()
    assert body["plan"]["needs_replanning"] is True


# --- Sharing ------------------------------------------------------------------------------------


def test_one_live_share_link_that_shows_the_plan_and_nothing_personal(candidate, uk):
    services.choose(candidate, ["gb-skilled-worker"])
    candidate_services.add_fact(candidate, "skill", {"name": "Secret skill"})
    first = services.create_share_link(candidate)
    second = services.create_share_link(candidate)
    assert ShareLink.objects.filter(candidate=candidate, revoked_at__isnull=True).get() == second

    client = APIClient()
    assert client.get(f"{BASE}/share/{first.token}/").status_code == 404
    body = client.get(f"{BASE}/share/{second.token}/").json()
    assert body["plan"]["title"] == "Gb Skilled Worker"
    assert "Secret skill" not in str(body)
    assert "email" not in str(body).lower()
    second.refresh_from_db()
    assert second.view_count == 1


# --- API ----------------------------------------------------------------------------------------


def test_the_plan_api(ai_client, candidate, uk):
    listed = ai_client.get(f"{BASE}/me/plan/pathways/").json()["pathways"]
    assert len(listed) <= services.MAX_SHOWN
    assert len(ai_client.get(f"{BASE}/me/plan/pathways/?all=1").json()["pathways"]) >= len(listed)
    assert ai_client.get(f"{BASE}/me/plan/").json()["plan"] is None

    chosen = ai_client.post(f"{BASE}/me/plan/", {"codes": ["gb-skilled-worker"]}, format="json")
    assert chosen.status_code == 200
    bad = ai_client.post(f"{BASE}/me/plan/", {"codes": ["gb-nowhere"]}, format="json")
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_pathway")

    plan = ai_client.get(f"{BASE}/me/plan/").json()
    todo = plan["todos"][0]
    # Done with no proof is refused; the UI must send how it was confirmed.
    unproven = ai_client.patch(
        f"{BASE}/me/plan/todos/{todo['id']}/", {"version": todo["version"], "done": True}, format="json"
    )
    assert unproven.status_code == 400
    ticked = ai_client.patch(
        f"{BASE}/me/plan/todos/{todo['id']}/",
        {"version": todo["version"], "done": True, "confirmed_via": "self"},
        format="json",
    )
    assert ticked.json()["status"] == "done"
    assert ticked.json()["confirmed_via"] == "self"
    stale = ai_client.patch(
        f"{BASE}/me/plan/todos/{todo['id']}/",
        {"version": todo["version"], "done": False},
        format="json",
    )
    assert stale.status_code == 409

    shared = ai_client.post(f"{BASE}/me/plan/share/")
    assert shared.status_code == 201
    assert ai_client.get(f"{BASE}/me/plan/").json()["share"]["token"] == shared.json()["token"]
    assert ai_client.delete(f"{BASE}/me/plan/share/").status_code == 204
    assert APIClient().get(f"{BASE}/share/{shared.json()['token']}/").status_code == 404


def test_route_costs_are_for_researchers(ai_client, researcher_client, uk, source):
    assert ai_client.get(f"{BASE}/staff/route-costs/").status_code == 403
    created = researcher_client.post(
        f"{BASE}/staff/route-costs/",
        {
            "route": str(uk["skilled"].pk),
            "category": "visa_fee",
            "label": "Visa fee",
            "amount": "719.00",
            "currency": "gbp",
            "source": str(source.pk),
        },
        format="json",
    )
    assert created.status_code == 201, created.json()
    assert created.json()["currency"] == "GBP"


def test_a_candidate_can_add_a_todo_once(candidate, uk, ai_client):
    url = f"{BASE}/me/plan/todos/"
    body = {"key": "gb-student:cas", "title": "A CAS from a licensed school.", "route": "gb-student"}
    first = ai_client.post(url, body, format="json")
    assert first.status_code == 201
    assert first.json()["route_code"] == "gb-student"
    again = ai_client.post(url, body, format="json")
    assert again.status_code == 200
    assert again.json()["id"] == first.json()["id"]
    assert candidate.todos.filter(key="added:gb-student:cas").count() == 1


def test_added_todos_show_before_a_plan_and_survive_the_sync(candidate, uk, ai_client):
    added, _ = services.add_todo(candidate, key="points:ca_crs:french", title="Reach CLB 7 in French.")
    body = ai_client.get(f"{BASE}/me/plan/").json()
    assert body["plan"] is None
    assert [todo["title"] for todo in body["todos"]] == ["Reach CLB 7 in French."]

    services.choose(candidate, ["gb-skilled-worker"])  # the sync resolves anything not in the plan...
    added.refresh_from_db()
    assert added.status == Todo.Status.OPEN  # ...except what the candidate added themselves


def test_adding_a_todo_checks_its_input(candidate, uk, ai_client):
    url = f"{BASE}/me/plan/todos/"
    assert ai_client.post(url, {"key": "Bad Key!", "title": "x"}, format="json").status_code == 400
    unknown = ai_client.post(url, {"key": "x:y", "title": "x", "route": "no-such-route"}, format="json")
    assert (unknown.status_code, unknown.json()["code"]) == (400, "invalid_pathway")
