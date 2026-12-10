"""/api/ai/v1/ — eligibility for the candidate, route pages, and the rule editor."""

from datetime import date

import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.rules.models import Route, RuleVersion
from apps.sources.models import Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def seeded(db):
    call_command("seed_rules")


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


def test_eligibility_needs_a_destination(ai_client, candidate):
    response = ai_client.get(f"{BASE}/me/eligibility/")
    assert (response.status_code, response.json()["code"]) == (400, "no_destination")


def test_eligibility_for_the_active_destination_puts_blocked_routes_first(ai_client, candidate, seeded):
    candidate_services.save_questionnaire(candidate, {"nationality": "NG"})
    candidate_services.choose_destination(candidate, "US")
    body = ai_client.get(f"{BASE}/me/eligibility/").json()
    assert body["country"] == "US"
    assert body["results"][0]["status"] == "blocked"
    assert body["results"][0]["route"]["code"] == "us-f1"
    h1b = next(r for r in body["results"] if r["route"]["code"] == "us-h1b")
    assert h1b["status"] == "eligible_if"
    assert h1b["gaps"]


def test_another_country_can_be_viewed_without_switching(ai_client, candidate, seeded):
    candidate_services.choose_destination(candidate, "US")
    body = ai_client.get(f"{BASE}/me/eligibility/?country=gb").json()
    assert body["country"] == "GB"
    assert candidate_services.active_destination(candidate).country == "US"
    assert ai_client.get(f"{BASE}/me/eligibility/?country=AU").status_code == 400


def test_route_detail_carries_the_trace(ai_client, candidate, seeded):
    body = ai_client.get(f"{BASE}/me/eligibility/gb-skilled-worker/").json()
    keys = {entry["key"] for entry in body["trace"]}
    assert {"job_offer", "salary_general", "salary_new_entrant", "english_b2"} <= keys
    assert all(entry["source_url"].startswith("https://www.gov.uk/") for entry in body["trace"])
    assert ai_client.get(f"{BASE}/me/eligibility/no-such-route/").status_code == 404


def test_compare_lists_all_seven_countries(ai_client, candidate, seeded):
    rows = ai_client.get(f"{BASE}/me/compare/").json()
    assert {row["country"] for row in rows} == {"DE", "GB", "CA", "IE", "NL", "CH", "US"}
    germany = next(row for row in rows if row["country"] == "DE")
    assert germany["best_route"]["code"] in {"de-blue-card", "de-opportunity-card", "de-ausbildung"}
    assert sum(germany["counts"].values()) == 3  # Blue Card, Opportunity Card, Ausbildung
    canada = next(row for row in rows if row["country"] == "CA")
    assert canada["best_status"] is None  # no routes seeded yet: said, not hidden


def test_changes_are_listed(ai_client, candidate, seeded):
    ai_client.get(f"{BASE}/me/compare/")
    candidate_services.save_questionnaire(candidate, {"nationality": "NG"})
    ai_client.get(f"{BASE}/me/compare/")
    changes = ai_client.get(f"{BASE}/me/changes/").json()
    assert any(c["route"]["code"] == "us-f1" and c["to_status"] == "blocked" for c in changes)


def test_route_pages_are_public_and_show_their_sources(seeded):
    client = APIClient()
    routes = client.get(f"{BASE}/routes/?country=gb").json()
    assert {route["code"] for route in routes} >= {"gb-skilled-worker", "gb-graduate", "gb-student"}
    detail = client.get(f"{BASE}/routes/gb-skilled-worker/").json()
    salary = next(r for r in detail["requirements"] if r["key"] == "salary_general")
    assert (salary["value"], salary["unit"], salary["is_stale"]) == (41700, "GBP", True)
    us = client.get(f"{BASE}/routes/us-f1/").json()
    assert us["nationality_gates"][0]["nationality"] == "NG"
    student = client.get(f"{BASE}/routes/gb-student/").json()
    assert [r["code"] for r in student["leads_to"]] == ["gb-graduate"]


# --- The rule editor -----------------------------------------------------------------------


def test_the_editor_is_for_researchers_only(ai_client, researcher_client):
    assert ai_client.get(f"{BASE}/staff/rules/").status_code == 403
    assert researcher_client.get(f"{BASE}/staff/rules/").status_code == 200
    variables = researcher_client.get(f"{BASE}/staff/rule-variables/").json()
    assert "offer.salary" in variables


def test_draft_submit_approve_over_http(researcher_client, make_staff, seeded):
    route = Route.objects.get(code="gb-skilled-worker")
    source = Source.objects.get(url="https://www.gov.uk/skilled-worker-visa")
    created = researcher_client.post(
        f"{BASE}/staff/rules/",
        {
            "route": str(route.pk),
            "key": "salary_general",
            "group": "salary",
            "description": "Salary at or above the general threshold",
            "logic": {">=": [{"var": "offer.salary"}, {"var": "$value"}]},
            "value": 42500,
            "unit": "GBP",
            "gap_text": "At least £{value} a year.",
            "source": str(source.pk),
            "effective_from": "2026-10-01",
        },
        format="json",
    )
    assert created.status_code == 201, created.json()
    draft_id = created.json()["id"]
    assert created.json()["status"] == "draft"

    bad_logic = researcher_client.patch(
        f"{BASE}/staff/rules/{draft_id}/", {"logic": {"eval": [1]}}, format="json"
    )
    assert bad_logic.status_code == 400

    researcher_client.post(f"{BASE}/staff/rules/{draft_id}/submit/")
    own = researcher_client.post(f"{BASE}/staff/rules/{draft_id}/approve/", {}, format="json")
    assert (own.status_code, own.json()["code"]) == (409, "four_eyes_required")

    second = APIClient()
    second.force_authenticate(make_staff("second@nasuru.com", can_research=True))
    preview = second.post(f"{BASE}/staff/rules/{draft_id}/preview/")
    assert preview.status_code == 200
    approved = second.post(
        f"{BASE}/staff/rules/{draft_id}/approve/", {"note": "gov.uk, 1 Oct"}, format="json"
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "published"
    assert approved.json()["approved_by_email"] == "second@nasuru.com"

    published_edit = second.patch(f"{BASE}/staff/rules/{draft_id}/", {"value": 1}, format="json")
    assert published_edit.status_code == 409
    assert second.delete(f"{BASE}/staff/rules/{draft_id}/").status_code == 409
    assert (
        RuleVersion.objects.get(route=route, key="salary_general", effective_to=date(2026, 10, 1)).value
        == 41700
    )
