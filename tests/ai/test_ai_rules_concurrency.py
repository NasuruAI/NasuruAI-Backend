"""Eligibility races: out-of-order recomputes and competing approvals."""

from collections import Counter
from datetime import date

import pytest
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.rules import engine, services
from apps.rules.models import EligibilityResult, Route, RuleVersion
from apps.sources.models import Source

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def setup(ai_user, make_staff):
    source = Source.objects.create(name="S", url="https://www.gov.uk/x")
    route = Route.objects.create(code="gb-x", country="GB", name="X", family="work")
    author = make_staff("a@nasuru.com", can_research=True)
    RuleVersion.objects.create(
        route=route,
        key="english",
        description="English B2",
        logic={">=": [{"var": "english.cefr_rank"}, 4]},
        gap_text="B2 English.",
        status="published",
        effective_from=date(2025, 1, 1),
        source=source,
        drafted_by=author,
        approved_by=author,
    )
    return candidate_services.get_or_create_candidate(ai_user), route, source, author


def test_racing_recomputes_leave_the_newest_result(setup, run_concurrently):
    candidate, route, _, _ = setup
    candidate_services.add_fact(candidate, "language", {"language": "English", "level": "C1"})  # version 1

    def write(i):
        # Half the threads carry an older computation (version 0, not eligible);
        # half the current one (version 1, eligible). Order is up to the scheduler.
        if i % 2:
            return engine._write(candidate, route, engine.RouteResult("eligible_if"), 0, 0).status
        return engine._write(candidate, route, engine.RouteResult("eligible"), 1, 0).status

    results, errors = run_concurrently(write, 8)
    assert errors == [None] * 8
    stored = EligibilityResult.objects.get(candidate=candidate, route=route)
    assert (stored.status, stored.profile_version) == ("eligible", 1)


def test_competing_approvals_publish_one_version(setup, make_staff, run_concurrently):
    _, route, source, author = setup
    drafts = [
        services.create_draft(
            route=route,
            key="salary",
            user=author,
            description="Salary",
            logic={"==": [1, 1]},
            value=40000 + i,
            gap_text="x",
            source=source,
            effective_from=timezone.localdate(),
        )
        for i in range(4)
    ]
    for draft in drafts:
        services.submit(draft.pk, author)
    reviewers = [make_staff(f"rev{i}@nasuru.com", can_research=True) for i in range(4)]

    def approve(i):
        try:
            services.approve(drafts[i].pk, reviewers[i])
            return "published"
        except services.RebaseRequired:
            return "rebase"

    results, errors = run_concurrently(approve, 4)
    assert errors == [None] * 4
    assert Counter(results) == {"published": 1, "rebase": 3}
    assert RuleVersion.objects.filter(route=route, key="salary", status="published").count() == 1
