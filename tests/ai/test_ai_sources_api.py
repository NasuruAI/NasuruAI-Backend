"""/api/ai/v1/ — public provenance endpoints and the researcher API."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.sources.models import Fact, FxRate, ReviewItem, Source
from apps.taskq.models import TaskRun

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"


@pytest.fixture
def source(db):
    return Source.objects.create(name="IND income requirements", url="https://ind.nl/en/x", country="NL")


# --- Public ----------------------------------------------------------------------


def test_a_source_line_is_public(source):
    body = APIClient().get(f"{BASE}/sources/{source.pk}/").json()
    assert body["name"] == "IND income requirements"
    assert body["is_stale"] is True  # never verified


def test_a_retired_source_is_not_found(source):
    source.is_active = False
    source.save()
    assert APIClient().get(f"{BASE}/sources/{source.pk}/").status_code == 404


def test_a_fact_carries_its_provenance(source):
    Fact.objects.create(source=source, key="nl.hsm.30-plus", label="HSM 30+", value=5942, unit="EUR")
    body = APIClient().get(f"{BASE}/facts/nl.hsm.30-plus/").json()
    assert body["value"] == 5942
    assert body["provenance"]["source_url"] == "https://ind.nl/en/x"
    assert body["provenance"]["is_stale"] is False


def test_freshness_is_public(source):
    Fact.objects.create(source=source, key="k", label="k", value=1)
    rows = APIClient().get(f"{BASE}/trust/freshness/?country=nl").json()
    assert rows == [
        {
            "country": "NL",
            "facts": 1,
            "fresh": 1,
            "stale": 0,
            "fresh_percent": 100.0,
            "sources": 1,
            "sources_failing": 0,
            "reviews_open": 0,
            "reviews_overdue": 0,
        }
    ]


def test_convert_to_naira(source):
    FxRate.objects.create(source=source, base="EUR", rate=Decimal("1612.5"), as_of=date(2026, 9, 22))
    body = APIClient().get(f"{BASE}/fx/convert/?amount=100&currency=EUR").json()
    assert body["converted"] == "161250"
    assert body["kind"] == "card"
    assert body["source_url"] == "https://ind.nl/en/x"


def test_convert_explains_what_is_missing(source):
    client = APIClient()
    missing = client.get(f"{BASE}/fx/convert/?amount=100&currency=CHF")
    assert (missing.status_code, missing.json()["code"]) == (404, "no_rate")
    assert client.get(f"{BASE}/fx/convert/?amount=-1&currency=EUR").status_code == 400
    assert client.get(f"{BASE}/fx/convert/?amount=1&currency=NGN").status_code == 400


# --- Staff permissions ---------------------------------------------------------------


def test_only_researchers_reach_the_staff_api(ai_client, make_staff):
    assert ai_client.get(f"{BASE}/staff/sources/").status_code == 403
    publisher = APIClient()
    publisher.force_authenticate(make_staff("editor@nasuru.com", can_publish_content=True))
    assert publisher.get(f"{BASE}/staff/sources/").status_code == 403
    assert APIClient().get(f"{BASE}/staff/sources/").status_code == 401


def test_a_superadmin_can_research_without_the_flag(make_staff):
    from apps.accounts.models import User

    client = APIClient()
    client.force_authenticate(make_staff("root@nasuru.com", role=User.Role.SUPERADMIN))
    assert client.get(f"{BASE}/staff/sources/").status_code == 200


# --- Staff: sources -------------------------------------------------------------------


def test_researchers_add_sources_with_normalised_country(researcher_client):
    response = researcher_client.post(
        f"{BASE}/staff/sources/",
        {
            "name": "UK Student visa",
            "url": "https://www.gov.uk/student-visa",
            "country": "gb",
            "kind": "official_page",
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    assert response.json()["country"] == "GB"
    assert response.json()["status"] == "new"


def test_deleting_a_source_retires_it(researcher_client, source):
    Fact.objects.create(source=source, key="k", label="k", value=1)  # PROTECT would block a real delete
    assert researcher_client.delete(f"{BASE}/staff/sources/{source.pk}/").status_code == 204
    source.refresh_from_db()
    assert source.is_active is False


def test_verify_needs_a_note_and_reports_what_it_reverified(researcher_client, source):
    Fact.objects.create(
        source=source, key="k", label="k", value=1, verified_at=timezone.now() - timedelta(days=60)
    )
    assert (
        researcher_client.post(f"{BASE}/staff/sources/{source.pk}/verify/", {}, format="json").status_code
        == 400
    )
    response = researcher_client.post(
        f"{BASE}/staff/sources/{source.pk}/verify/", {"note": "Checked table 2."}, format="json"
    )
    assert response.json() == {"facts_reverified": 1}
    history = researcher_client.get(f"{BASE}/staff/sources/{source.pk}/history/").json()
    assert history[0]["action"] == "researcher_verified"
    assert history[0]["note"] == "Checked table 2."


def test_verify_is_refused_while_a_change_is_unreviewed(researcher_client, source):
    ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)
    response = researcher_client.post(
        f"{BASE}/staff/sources/{source.pk}/verify/", {"note": "x"}, format="json"
    )
    assert (response.status_code, response.json()["code"]) == (409, "open_review")


def test_check_now_enqueues_one_owned_task(researcher_client, researcher, source):
    first = researcher_client.post(f"{BASE}/staff/sources/{source.pk}/check-now/")
    second = researcher_client.post(f"{BASE}/staff/sources/{source.pk}/check-now/")
    assert first.status_code == 202
    assert first.json()["task_id"] == second.json()["task_id"]
    task = TaskRun.objects.get()
    assert (task.owner, task.priority) == (researcher, 3)
    assert researcher_client.get(f"{BASE}/tasks/{task.pk}/").status_code == 200


def test_the_list_shows_open_review_counts(researcher_client, source):
    ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)
    rows = researcher_client.get(f"{BASE}/staff/sources/?country=NL").json()["results"]
    assert rows[0]["open_reviews"] == 1


# --- Staff: review queue ---------------------------------------------------------------


def test_the_queue_filters_overdue_items(researcher_client, source):
    ReviewItem.objects.create(
        source=source, kind="content_changed", detected_at=timezone.now() - timedelta(days=3)
    )
    other = Source.objects.create(name="Other", url="https://x.gov/y")
    ReviewItem.objects.create(source=other, kind="content_changed")
    rows = researcher_client.get(f"{BASE}/staff/review-items/?overdue=1").json()["results"]
    assert len(rows) == 1
    assert rows[0]["is_overdue"] is True


def test_resolving_twice_is_a_conflict(researcher_client, source):
    item = ReviewItem.objects.create(source=source, kind="content_changed", diff="-a\n+b")
    url = f"{BASE}/staff/review-items/{item.pk}/resolve/"
    first = researcher_client.post(
        url, {"resolution": "no_change_needed", "note": "Typo fix only."}, format="json"
    )
    assert first.status_code == 200
    assert first.json()["status"] == "no_change_needed"
    assert first.json()["resolved_by_email"] == "researcher@nasuru.com"
    second = researcher_client.post(url, {"resolution": "dismissed", "note": "late"}, format="json")
    assert (second.status_code, second.json()["code"]) == (409, "already_resolved")


def test_resolve_validates_its_input(researcher_client, source):
    item = ReviewItem.objects.create(source=source, kind="content_changed")
    url = f"{BASE}/staff/review-items/{item.pk}/resolve/"
    assert (
        researcher_client.post(url, {"resolution": "approved", "note": "x"}, format="json").status_code == 400
    )
    assert researcher_client.post(url, {"resolution": "dismissed"}, format="json").status_code == 400


def test_staff_freshness_and_fx_rates(researcher_client, source):
    assert researcher_client.get(f"{BASE}/staff/freshness/").status_code == 200
    response = researcher_client.post(
        f"{BASE}/staff/fx-rates/",
        {
            "base": "usd",
            "quote": "ngn",
            "kind": "card",
            "rate": "1378.00",
            "as_of": "2026-08-03",
            "source": str(source.pk),
        },
        format="json",
    )
    assert response.status_code == 201, response.json()
    assert (response.json()["base"], response.json()["quote"]) == ("USD", "NGN")
    assert response.json()["provenance"]["source_name"] == "IND income requirements"
