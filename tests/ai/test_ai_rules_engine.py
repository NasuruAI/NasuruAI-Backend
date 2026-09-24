"""apps.rules — the engine, the stored results, recomputation and the four-eyes workflow."""

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.rules import context as context_builder
from apps.rules import engine, services
from apps.rules.context import VARIABLES
from apps.rules.models import (
    EligibilityChange,
    EligibilityResult,
    NationalityGate,
    Route,
    RulesetVersion,
    RuleVersion,
)
from apps.sources.models import Source
from apps.taskq import api as taskq
from apps.taskq.models import ClockTimestamp, TaskRun

pytestmark = pytest.mark.django_db
GOLDEN = Path(__file__).parent / "golden" / "rules"
LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


@pytest.fixture
def source(db):
    return Source.objects.create(
        name="Home Office", url="https://www.gov.uk/skilled-worker-visa", country="GB"
    )


@pytest.fixture
def seeder(django_user_model):
    return django_user_model.objects.create_user(email="seed@nasuru.local", password="pass-word-1234")


@pytest.fixture
def route(db):
    return Route.objects.create(
        code="gb-skilled-worker", country="GB", name="Skilled Worker visa", family="work"
    )


def rule(
    route,
    source,
    approver,
    key,
    logic,
    *,
    group="",
    value=None,
    unit="",
    closable=True,
    stale=False,
    gap=None,
    effective_from=date(2025, 1, 1),
):
    fields = {}
    if stale:
        fields = {"verified_at": LONG_AGO, "recheck_after": LONG_AGO}
    return RuleVersion.objects.create(
        route=route,
        key=key,
        group=group,
        description=f"{key} requirement",
        logic=logic,
        value=value,
        unit=unit,
        gap_text=gap or f"Meet {key}.",
        closable=closable,
        status="published",
        effective_from=effective_from,
        source=source,
        drafted_by=approver,
        approved_by=approver,
        **fields,
    )


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


# --- Golden files ---------------------------------------------------------------------


def _golden_cases():
    for path in sorted(GOLDEN.glob("*.json")):
        spec = json.loads(path.read_text(encoding="utf-8"))
        for case in spec["cases"]:
            yield pytest.param(spec, case, id=f"{path.stem}: {case['name']}")


@pytest.mark.parametrize(("spec", "case"), list(_golden_cases()))
def test_golden(spec, case, source, seeder):
    route = Route.objects.create(
        code=spec["route"]["code"], country=spec["route"]["country"], name="x", family="work"
    )
    rules = [
        rule(
            route,
            source,
            seeder,
            r["key"],
            r["logic"],
            group=r.get("group", ""),
            value=r.get("value"),
            unit=r.get("unit", ""),
            closable=r.get("closable", True),
            gap=r["gap_text"],
        )
        for r in spec["rules"]
    ]
    gates = [
        NationalityGate.objects.create(
            route=route,
            nationality=g["nationality"],
            effect=g["effect"],
            note=g["note"],
            effective_from=date.fromisoformat(g["effective_from"]),
            source=source,
        )
        for g in spec.get("gates", [])
    ]
    result = engine.evaluate_route({"today": spec["today"], **case["context"]}, rules, gates)
    expected = case["expected"]
    assert result.status == expected["status"]
    assert sorted(gap["key"] for gap in result.gaps) == expected["gap_keys"]
    for key, text in expected.get("gap_texts", {}).items():
        assert next(g["text"] for g in result.gaps if g["key"] == key) == text
    if "reasons" in expected:
        assert result.reasons == expected["reasons"]


def test_the_golden_suite_is_not_empty():
    assert len(list(_golden_cases())) >= 8


# --- evaluate_route ------------------------------------------------------------------------


def test_a_requirement_the_candidate_cannot_meet_means_not_eligible(route, source, seeder):
    age_cap = rule(route, source, seeder, "age_cap", {"<=": [{"var": "age"}, 30]}, closable=False)
    result = engine.evaluate_route({"age": 35}, [age_cap], [])
    assert result.status == "not_eligible"
    assert result.reasons == ["age_cap requirement"]
    assert result.gaps == []


def test_unknown_is_never_not_eligible_even_when_unclosable(route, source, seeder):
    age_cap = rule(route, source, seeder, "age_cap", {"<=": [{"var": "age"}, 30]}, closable=False)
    result = engine.evaluate_route({}, [age_cap], [])
    assert result.status == "eligible_if"
    assert result.gaps[0]["unknown"] is True


def test_passing_only_on_a_stale_rule_is_not_eligible_yet(route, source, seeder):
    salary = rule(route, source, seeder, "salary", {">=": [{"var": "offer.salary"}, 1]}, stale=True)
    result = engine.evaluate_route({"offer": {"salary": 5}}, [salary], [])
    assert result.status == "eligible_if"
    assert result.uses_stale_rules
    assert result.gaps[0]["key"] == "stale"


def test_a_route_without_rules_says_so_honestly(route):
    result = engine.evaluate_route({}, [], [])
    assert result.status == "eligible_if"
    assert result.gaps[0]["key"] == "rules_pending"


def test_the_trace_shows_inputs_values_and_sources(route, source, seeder):
    salary = rule(
        route,
        source,
        seeder,
        "salary",
        {">=": [{"var": "offer.salary"}, {"var": "$value"}]},
        value=41700,
        unit="GBP",
    )
    trace = engine.evaluate_route({"offer": {"salary": 40000}}, [salary], []).trace[0]
    assert trace["outcome"] == "fail"
    assert trace["inputs"] == {"offer.salary": 40000}
    assert (trace["value"], trace["unit"]) == (41700, "GBP")
    assert trace["source_url"] == "https://www.gov.uk/skilled-worker-visa"


def test_gap_messages_format_the_value(route, source, seeder):
    salary = rule(
        route,
        source,
        seeder,
        "salary",
        {">=": [{"var": "offer.salary"}, {"var": "$value"}]},
        value=41700,
        unit="GBP",
        gap="At least £{value} ({unit}) a year.",
    )
    assert engine.evaluate_route({}, [salary], []).gaps[0]["text"] == "At least £41,700 (GBP) a year."


# --- Context -------------------------------------------------------------------------------


def test_the_context_derives_what_rules_need(candidate):
    candidate_services.save_questionnaire(candidate, {"nationality": "NG", "date_of_birth": date(1998, 1, 1)})
    candidate_services.add_fact(
        candidate, "education", {"qualification": "B.Sc.", "level": "bachelor", "institution": "UNILAG"}
    )
    candidate_services.add_fact(candidate, "test_score", {"test": "IELTS", "overall": "7.0"})
    candidate_services.add_fact(candidate, "test_score", {"test": "IELTS", "overall": "7.5"})
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "A2"})
    context = context_builder.build(candidate_services.confirmed_profile(candidate), today=date(2026, 9, 23))
    assert context["nationality"] == "NG" and context["nationalities"] == ["NG"]
    assert context["age"] == candidate_services.age_on(date(1998, 1, 1))
    assert context["education"] == {"highest_rank": 4, "has_degree": True}
    assert context["tests"] == {"IELTS": 7.5}
    assert context["german"] == {"cefr_rank": 2}
    assert "english" not in context  # unknown, not zero
    assert "offer" not in context


def test_every_variable_the_seeded_rules_read_is_documented():
    call_command("seed_rules")

    def paths(node):
        if isinstance(node, dict):
            if "var" in node:
                target = node["var"][0] if isinstance(node["var"], list) else node["var"]
                if isinstance(target, str) and target and target != "$value":
                    yield target
            for value in node.values():
                yield from paths(value)
        elif isinstance(node, list):
            for value in node:
                yield from paths(value)

    used = {path for version in RuleVersion.objects.all() for path in paths(version.logic)}
    assert used, "the seed has rules"
    assert used <= set(VARIABLES), f"undocumented: {sorted(used - set(VARIABLES))}"


# --- Stored results --------------------------------------------------------------------------


@pytest.fixture
def uk(route, source, seeder):
    rule(route, source, seeder, "english_b2", {">=": [{"var": "english.cefr_rank"}, 4]})
    return route


def test_results_are_stored_for_every_active_route_with_versions(candidate, uk):
    Route.objects.create(code="ca-express-entry", country="CA", name="Express Entry", family="permanent")
    results = engine.compute_for_candidate(candidate)
    assert len(results) == 2
    stored = EligibilityResult.objects.get(candidate=candidate, route=uk)
    assert stored.status == "eligible_if"
    assert (stored.profile_version, stored.ruleset_version) == (0, 0)


def test_a_status_change_is_recorded_once(candidate, uk):
    engine.compute_for_candidate(candidate)
    candidate_services.add_fact(candidate, "language", {"language": "English", "level": "C1"})
    engine.compute_for_candidate(candidate)
    engine.compute_for_candidate(candidate)  # same versions again: no second change
    change = EligibilityChange.objects.get()
    assert (change.from_status, change.to_status, change.cause) == ("eligible_if", "eligible", "profile")


def test_an_older_computation_never_overwrites_a_newer_one(candidate, uk):
    engine.compute_for_candidate(candidate)
    candidate_services.add_fact(candidate, "language", {"language": "English", "level": "C1"})
    engine.compute_for_candidate(candidate)
    result = EligibilityResult.objects.get(candidate=candidate, route=uk)
    assert result.status == "eligible"

    stale = engine.RouteResult(status="not_eligible")
    kept = engine._write(candidate, uk, stale, profile_version=0, ruleset_version=0)
    assert kept.status == "eligible"
    assert EligibilityResult.objects.get(pk=result.pk).status == "eligible"


def test_results_are_current_only_for_the_current_versions_and_day(candidate, uk):
    assert not engine.results_are_current(candidate)
    engine.compute_for_candidate(candidate)
    assert engine.results_are_current(candidate)
    candidate_services.add_fact(candidate, "skill", {"name": "SQL"})
    assert not engine.results_are_current(candidate)


# --- Recompute on change -------------------------------------------------------------------------


def test_a_profile_change_queues_one_coalesced_recompute(candidate, uk, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        for level in ("B1", "B2", "C1"):
            candidate_services.add_fact(
                candidate, "language", {"language": f"English {level}", "level": level}
            )
    tasks = TaskRun.objects.filter(kind="rules.recompute_candidate")
    assert tasks.count() == 1
    task = tasks.get()
    assert task.coalesce_key == f"rules.recompute:{candidate.pk}"
    assert task.not_before > timezone.now()  # debounced

    TaskRun.objects.filter(pk=task.pk).update(not_before=ClockTimestamp())  # the queue's own clock
    taskq.drain()
    assert EligibilityResult.objects.filter(candidate=candidate).exists()


def test_recompute_all_fans_out_at_low_priority(candidate, uk, django_user_model):
    candidate_services.get_or_create_candidate(
        django_user_model.objects.create_user(email="b@x.com", password="pass-word-1234")
    )
    services.schedule_recompute_all()
    taskq.drain(max_tasks=1)
    fan_out = TaskRun.objects.filter(kind="rules.recompute_candidate")
    assert fan_out.count() == 2
    assert set(fan_out.values_list("priority", flat=True)) == {7}


# --- Four-eyes workflow ------------------------------------------------------------------------------


@pytest.fixture
def researchers(make_staff):
    return make_staff("r1@nasuru.com", can_research=True), make_staff("r2@nasuru.com", can_research=True)


def draft(route, source, author, value=43000, key="salary", effective_from=None):
    return services.create_draft(
        route=route,
        key=key,
        user=author,
        description="Salary threshold",
        logic={">=": [{"var": "offer.salary"}, {"var": "$value"}]},
        value=value,
        unit="GBP",
        gap_text="At least £{value}.",
        source=source,
        effective_from=effective_from or timezone.localdate(),
    )


def test_publishing_needs_a_second_researcher(route, source, researchers, django_capture_on_commit_callbacks):
    author, reviewer = researchers
    version = draft(route, source, author)
    services.submit(version.pk, author)
    with pytest.raises(services.FourEyesRequired):
        services.approve(version.pk, author)
    before = engine.current_ruleset_version()
    with django_capture_on_commit_callbacks(execute=True):
        published = services.approve(version.pk, reviewer, note="Checked against gov.uk table 1.")
    assert (published.status, published.approved_by) == ("published", reviewer)
    assert not published.is_stale
    assert engine.current_ruleset_version() == before + 1
    assert TaskRun.objects.filter(kind="rules.recompute_all").exists()


def test_a_new_version_closes_the_old_one_and_never_overlaps(route, source, researchers):
    author, reviewer = researchers
    old = rule(route, source, reviewer, "salary", {"==": [1, 1]}, value=41700)
    version = draft(route, source, author, effective_from=date(2026, 10, 1))
    assert version.based_on == old
    services.submit(version.pk, author)
    services.approve(version.pk, reviewer)
    old.refresh_from_db()
    assert old.effective_to == date(2026, 10, 1)

    with pytest.raises(IntegrityError), transaction.atomic():
        RuleVersion.objects.filter(pk=old.pk).update(effective_to=None)  # the database forbids the overlap


def test_approval_refuses_a_draft_based_on_an_outdated_version(route, source, researchers):
    author, reviewer = researchers
    first = draft(route, source, author, value=42000)
    second = draft(route, source, author, value=43000)
    for version in (first, second):
        services.submit(version.pk, author)
    services.approve(first.pk, reviewer)
    with pytest.raises(services.RebaseRequired):
        services.approve(second.pk, reviewer)


def test_a_future_dated_change_is_recomputed_on_its_date(route, source, researchers):
    author, reviewer = researchers
    start = timezone.localdate() + timedelta(days=10)
    version = draft(route, source, author, effective_from=start)
    services.submit(version.pk, author)
    services.approve(version.pk, reviewer)
    scheduled = TaskRun.objects.filter(kind="rules.recompute_all").order_by("not_before").last()
    assert timezone.localtime(scheduled.not_before).date() == start  # 00:05 in Lagos time
    # Not in force yet:
    assert engine.rules_in_force([route.pk], timezone.localdate()) == {}
    assert engine.rules_in_force([route.pk], start)[route.pk][0].pk == version.pk


def test_published_versions_cannot_be_edited_and_rejections_need_a_reason(route, source, researchers):
    author, reviewer = researchers
    version = draft(route, source, author)
    services.submit(version.pk, author)
    with pytest.raises(ValueError):
        services.reject(version.pk, reviewer, "  ")
    services.reject(version.pk, reviewer, "Cite the table, not the news article.")
    services.submit(version.pk, author)  # revised and resubmitted
    services.approve(version.pk, reviewer)
    with pytest.raises(services.InvalidTransition):
        services.update_draft(RuleVersion.objects.get(pk=version.pk), value=1)


def test_impact_preview_counts_status_moves_without_writing(route, source, researchers, candidate):
    author, _ = researchers
    rule(route, source, author, "salary", {"==": [1, 1]})
    version = draft(route, source, author)  # the draft needs an offer, the current rule doesn't
    impact = services.preview_impact(version)
    assert impact == {"candidates_checked": 1, "changes": {"eligible→eligible_if": 1}}
    assert not EligibilityResult.objects.exists()


def test_the_seed_is_unverified_and_therefore_never_eligible(candidate):
    call_command("seed_rules")
    call_command("seed_rules")  # idempotent
    assert RulesetVersion.objects.get().version >= 1
    assert all(version.is_stale for version in RuleVersion.objects.all())
    candidate_services.save_questionnaire(candidate, {"nationality": "NG"})
    engine.compute_for_candidate(candidate)
    statuses = dict(
        EligibilityResult.objects.filter(candidate=candidate).values_list("route__code", "status")
    )
    assert statuses["us-f1"] == "blocked"
    assert "eligible" not in statuses.values()
