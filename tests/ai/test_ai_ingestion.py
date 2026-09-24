"""apps.ingestion — adapters against recorded responses, storing polls, failures, scheduling.

No test here touches the network: ``http_get_json`` is replaced by a fake that
serves the recorded files in tests/ai/fixtures/ingestion/.
"""

import copy
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.ingestion import http, services
from apps.ingestion.adapters import ADAPTERS, adzuna
from apps.ingestion.models import Feed, IngestionRun, RawPosting
from apps.ingestion.signals import postings_changed
from apps.taskq import api as taskq
from apps.taskq.models import ClockTimestamp, TaskRun
from apps.taskq.worker import execute

pytestmark = pytest.mark.django_db
FIXTURES = Path(__file__).parent / "fixtures" / "ingestion"
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"
LEVER = "https://api.lever.co/v0/postings/acme"
ASHBY = "https://api.ashbyhq.com/posting-api/job-board/acme"


def load(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def api(monkeypatch, settings):
    """A fake network. ``api[url] = body`` or ``(status, body)``; requests recorded."""
    settings.INGESTION_RATE_LIMIT_ENABLED = False

    class Api(dict):
        calls: list

    fake = Api()
    fake.calls = []

    def get(url, params, headers, timeout):
        fake.calls.append((url, dict(params or {}), headers))
        entry = fake.get(url, (404, None))
        if isinstance(entry, Exception):
            raise entry
        status, body = entry if isinstance(entry, tuple) else (200, entry)
        return status, {}, copy.deepcopy(body)

    monkeypatch.setattr(http, "http_get_json", get)
    return fake


def feed(provider="greenhouse", identifier="acme", **extra):
    return Feed.objects.create(provider=provider, identifier=identifier, employer_name="Acme", **extra)


def poll(f):
    enqueued = taskq.enqueue("ingestion.poll_feed", {"feed_id": str(f.pk)})
    execute(enqueued.id)
    return TaskRun.objects.get(pk=enqueued.id)


# --- Adapters ------------------------------------------------------------------------------


def test_greenhouse_is_normalised_sanitised_and_deduplicated(api):
    api[GREENHOUSE] = load("greenhouse.json")
    postings, dropped = ADAPTERS["greenhouse"](feed())
    assert dropped == 1  # the untitled item
    analyst = postings[0]
    assert (analyst.external_id, analyst.countries, analyst.department) == ("4012345", ["GB"], "Analytics")
    assert "<strong>data</strong>" in analyst.description_html
    assert "script" not in analyst.description_html
    assert analyst.description_text == "Join our data team."
    assert analyst.posted_at == datetime(2026, 9, 15, 13, 0, tzinfo=UTC)  # 09:00 at -04:00
    assert postings[1].countries == ["CA"] and postings[1].remote is True
    assert api.calls[0][1] == {"content": "true"}
    assert "NasuruAI-jobs" in api.calls[0][2]["User-Agent"]


def test_lever_reads_salary_dates_and_workplace(api):
    api[LEVER] = load("lever.json")
    senior, support = ADAPTERS["lever"](feed("lever"))[0]
    assert senior.countries == ["DE"]
    assert (senior.salary_min, senior.salary_max, senior.salary_currency, senior.salary_period) == (
        Decimal("65000"),
        Decimal("85000"),
        "EUR",
        "year",
    )
    assert senior.posted_at.year == 2025
    assert senior.remote is None and support.remote is True
    assert senior.apply_url.endswith("/apply")


def test_ashby_reads_the_salary_component_and_address(api):
    api[ASHBY] = load("ashby.json")
    (engineer,), dropped = ADAPTERS["ashby"](feed("ashby"))
    assert engineer.countries == ["NL"]
    assert (engineer.salary_min, engineer.salary_currency, engineer.salary_period) == (
        Decimal("72000"),
        "EUR",
        "year",
    )
    assert engineer.remote is False
    assert api.calls[0][1] == {"includeCompensation": "true"}


def test_adzuna_needs_credentials(api, settings):
    settings.ADZUNA_APP_ID = ""
    with pytest.raises(http.NotFound):
        adzuna(feed("adzuna", "gb-data", params={"country": "gb", "what": "data analyst"}))


def test_adzuna_paginates_flags_predicted_salaries_and_sets_currency(api, settings):
    settings.ADZUNA_APP_ID, settings.ADZUNA_APP_KEY = "id", "key"
    api["https://api.adzuna.com/v1/api/jobs/gb/search/1"] = load("adzuna_page1.json")
    postings, dropped = adzuna(feed("adzuna", "gb-data", params={"country": "gb", "what": "data analyst"}))
    assert len(api.calls) == 1  # a short page ends the search
    assert api.calls[0][1]["what"] == "data analyst"
    first, second = postings
    assert first.title == "Data Analyst"  # tags stripped
    assert (first.salary_currency, first.salary_is_estimate, first.countries) == ("GBP", False, ["GB"])
    assert second.salary_is_estimate is True


# --- Storing polls -----------------------------------------------------------------------------


def test_a_poll_stores_postings_and_a_run(api):
    api[GREENHOUSE] = load("greenhouse.json")
    f = feed()
    task = poll(f)
    assert task.result == {"fetched": 3, "created": 2, "updated": 0, "closed": 0, "dropped": 1}
    assert RawPosting.objects.filter(feed=f).count() == 2  # the duplicate id stored once
    f.refresh_from_db()
    assert (f.status, f.open_postings) == ("ok", 2)
    assert IngestionRun.objects.get().status == "ok"


def test_an_unchanged_poll_changes_nothing_and_a_real_change_updates(api):
    body = load("greenhouse.json")
    api[GREENHOUSE] = body
    f = feed()
    poll(f)
    assert poll(f).result["updated"] == 0

    body["jobs"][0]["title"] = "Senior Data Analyst"
    body["jobs"][0]["updated_at"] = "2026-09-22T00:00:00Z"
    assert poll(f).result["updated"] == 1
    assert RawPosting.objects.get(external_id="4012345").title == "Senior Data Analyst"


def test_a_job_that_disappears_from_a_board_closes_and_can_reopen(api):
    body = load("greenhouse.json")
    api[GREENHOUSE] = body
    f = feed()
    poll(f)
    removed = body["jobs"].pop(0)
    assert poll(f).result["closed"] == 1
    assert RawPosting.objects.get(external_id="4012345").closed_at is not None

    body["jobs"].insert(0, removed)
    assert poll(f).result["updated"] == 1
    assert RawPosting.objects.get(external_id="4012345").closed_at is None


def test_search_results_close_only_after_a_long_absence(api, settings):
    settings.ADZUNA_APP_ID, settings.ADZUNA_APP_KEY = "id", "key"
    url = "https://api.adzuna.com/v1/api/jobs/gb/search/1"
    body = load("adzuna_page1.json")
    api[url] = body
    f = feed("adzuna", "gb-data", params={"country": "gb", "what": "data analyst"})
    poll(f)
    body["results"].pop()
    assert poll(f).result["closed"] == 0  # absent from one search page means nothing yet
    RawPosting.objects.filter(external_id="5002").update(last_seen_at=timezone.now() - timedelta(days=15))
    assert poll(f).result["closed"] == 1


def test_changes_are_announced_after_commit(api, django_capture_on_commit_callbacks):
    api[GREENHOUSE] = load("greenhouse.json")
    received = []
    postings_changed.connect(lambda **kw: received.append(kw), weak=False, dispatch_uid="t-ingest")
    try:
        with django_capture_on_commit_callbacks(execute=True):
            poll(feed())
    finally:
        postings_changed.disconnect(dispatch_uid="t-ingest")
    assert len(received) == 1
    assert len(received[0]["created"]) == 2 and received[0]["closed"] == []


# --- Failures --------------------------------------------------------------------------------------


def test_a_missing_board_is_recorded_not_retried_and_switched_off_after_three(api):
    f = feed(identifier="ghost")
    for _ in range(3):
        task = poll(f)
        assert task.state == "succeeded"
        assert task.attempts == 1
    f.refresh_from_db()
    assert (f.status, f.is_active, f.consecutive_failures) == ("not_found", False, 3)
    assert IngestionRun.objects.filter(status="failed").count() == 3


def test_a_flaky_source_retries_and_is_recorded_on_the_last_attempt(api):
    api[GREENHOUSE] = (503, None)
    f = feed()
    enqueued = taskq.enqueue("ingestion.poll_feed", {"feed_id": str(f.pk)})
    assert execute(enqueued.id) == "retry"
    f.refresh_from_db()
    assert f.consecutive_failures == 0
    for _ in range(3):
        TaskRun.objects.filter(pk=enqueued.id).update(not_before=ClockTimestamp())  # the queue's own clock
        execute(enqueued.id)
    f.refresh_from_db()
    assert (f.status, f.consecutive_failures) == ("failing", 1)


def test_rate_limited_responses_carry_retry_after(monkeypatch, settings):
    settings.INGESTION_RATE_LIMIT_ENABLED = False
    monkeypatch.setattr(http, "http_get_json", lambda *a: (429, {"retry-after": "90"}, None))
    with pytest.raises(http.SourceFailed) as info:
        http.get_json(GREENHOUSE)
    assert info.value.retry_after == 90


# --- Scheduling and staff API ----------------------------------------------------------------------


def test_due_feeds_are_scheduled_once(db):
    due = feed()
    feed(identifier="recent", last_polled_at=timezone.now())
    feed(identifier="off", is_active=False)
    assert services.schedule_due_polls() == 1
    assert services.schedule_due_polls() == 0
    assert TaskRun.objects.get().payload == {"feed_id": str(due.pk)}


def test_feeds_are_managed_by_moderators(make_staff):
    moderator, researcher = APIClient(), APIClient()
    moderator.force_authenticate(make_staff("m@nasuru.com", can_moderate_listings=True))
    researcher.force_authenticate(make_staff("r@nasuru.com", can_research=True))
    base = "/api/ai/v1/staff/feeds/"
    assert researcher.get(base).status_code == 403
    bad = moderator.post(base, {"provider": "adzuna", "identifier": "gb-data"}, format="json")
    assert bad.status_code == 400
    created = moderator.post(
        base, {"provider": "greenhouse", "identifier": "acme", "employer_name": "Acme"}, format="json"
    )
    assert created.status_code == 201
    polled = moderator.post(f"{base}{created.json()['id']}/poll-now/")
    assert polled.status_code == 202
    assert TaskRun.objects.get(pk=polled.json()["task_id"]).priority == 3
    assert moderator.get("/api/ai/v1/staff/postings/").status_code == 200
    assert moderator.get("/api/ai/v1/staff/ingestion-runs/").status_code == 200
