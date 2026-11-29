"""apps.sources — normalisation, polite fetching, the freshness workflow and FX."""

import json
from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import quote

import pytest
from django.core.management import call_command
from django.utils import timezone

from apps.core.models import AuditLog
from apps.sources import fetch, fx, normalize, services
from apps.sources.models import Fact, FreshnessLog, FxRate, ReviewItem, Source
from apps.taskq import api as taskq
from apps.taskq.errors import Waiting
from apps.taskq.models import ClockTimestamp, TaskRun
from apps.taskq.ratelimit import TokenBucket
from apps.taskq.worker import execute

pytestmark = pytest.mark.django_db

URL = "https://www.gov.uk/skilled-worker-visa"


def page(body: str) -> str:
    return f"""<html><head><script>track()</script><style>p{{}}</style></head>
    <body><header>GOV.UK</header><nav>Menu</nav>
    <main>{body}<p>Last updated: 21 September 2026</p></main>
    <div class="cookie">We use cookies. Accept cookie settings</div>
    <footer>© Crown copyright 2026</footer></body></html>"""


@pytest.fixture
def source(db):
    return Source.objects.create(
        name="UK Skilled Worker visa", url=URL, country="GB", publisher="Home Office"
    )


@pytest.fixture
def fact(source):
    return Fact.objects.create(
        source=source,
        key="gb.skilled_worker.salary_min",
        label="Skilled Worker general salary threshold",
        country="GB",
        value=41700,
        unit="GBP",
        verified_at=timezone.now() - timedelta(days=40),
    )


def run_check(source) -> dict:
    enqueued = taskq.enqueue("sources.check", {"source_id": str(source.pk)})
    execute(enqueued.id)
    task = TaskRun.objects.get(pk=enqueued.id)
    return task.result or {"state": task.state}


def age(fact_obj, days=40):
    Fact.objects.filter(pk=fact_obj.pk).update(
        verified_at=timezone.now() - timedelta(days=days),
        recheck_after=timezone.now() - timedelta(days=days - 30),
    )
    fact_obj.refresh_from_db()


# --- Normalisation -------------------------------------------------------------


def test_only_the_main_content_survives_normalisation():
    text = normalize.html_to_text(page("<h1>Skilled Worker</h1><p>You must earn £41,700.</p>"))
    assert text == "Skilled Worker\nYou must earn £41,700."


def test_noise_changes_do_not_change_the_hash():
    a = normalize.normalize(page("<p>Salary £41,700</p>"), "text/html")
    b = normalize.normalize(
        page("<p>Salary £41,700</p>").replace("21 September", "22 September").replace("track()", "t2()"),
        "text/html",
    )
    assert normalize.content_hash(a) == normalize.content_hash(b)


def test_a_real_change_changes_the_hash():
    a = normalize.normalize(page("<p>Salary £41,700</p>"), "text/html")
    b = normalize.normalize(page("<p>Salary £43,000</p>"), "text/html")
    assert normalize.content_hash(a) != normalize.content_hash(b)


def test_pages_without_main_fall_back_to_the_body_minus_chrome():
    text = normalize.html_to_text("<html><body><nav>x</nav><p>Content</p><footer>y</footer></body></html>")
    assert text == "Content"


def test_json_and_csv_are_canonical():
    assert normalize.normalize('{"b": 1, "a": 2}', "application/json") == normalize.normalize(
        '{"a":2,"b":1}', "application/json"
    )
    assert (
        normalize.normalize("name,city\nZed,Leeds\nAda,Bath", "text/csv") == "name,city\nAda,Bath\nZed,Leeds"
    )


# --- Fetching --------------------------------------------------------------------


def test_robots_disallow_blocks_the_fetch(web):
    web["https://www.gov.uk/robots.txt"] = (200, "User-agent: *\nDisallow: /skilled-worker-visa")
    with pytest.raises(fetch.FetchBlocked):
        fetch.fetch(URL)


def test_an_honest_user_agent_and_conditional_headers_are_sent(web):
    web[URL] = (304, "")
    result = fetch.fetch(URL, etag='"abc"', last_modified="Mon, 21 Sep 2026 10:00:00 GMT")
    assert result.not_modified
    _, headers = web.requests[-1]
    assert headers["If-None-Match"] == '"abc"'
    assert "NasuruAI-freshness" in headers["User-Agent"]


def test_server_errors_are_retryable_and_carry_retry_after(web):
    web[URL] = (429, "slow down", {"retry-after": "120"})
    with pytest.raises(fetch.FetchFailed) as info:
        fetch.fetch(URL)
    assert info.value.status == 429
    assert info.value.retry_after == 120


def test_network_errors_are_retryable(web):
    web[URL] = ConnectionError("reset")
    with pytest.raises(fetch.FetchFailed):
        fetch.fetch(URL)


def test_an_open_circuit_makes_the_task_wait_instead_of_calling(web, redis, settings, monkeypatch):
    settings.SOURCES_RATE_LIMIT_ENABLED = True
    # Isolate the breaker from the rate limit. A high rate isn't enough: the
    # bucket refills per millisecond with a burst of 2, and these mocked fetches
    # are fast enough that a third can land in the same millisecond and wait.
    monkeypatch.setattr(TokenBucket, "take_or_wait", lambda self, cost=1: None)
    web[URL] = (503, "down")
    for _ in range(5):
        with pytest.raises(fetch.FetchFailed):
            fetch.fetch(URL)
    calls = len(web.requests)
    with pytest.raises(Waiting):
        fetch.fetch(URL)
    assert len(web.requests) == calls, "no request while the circuit is open"


# --- WAF-protected hosts, fetched through Playwright -----------------------------

WAF_URL = "https://www.make-it-in-germany.com/en/visa/blue-card"


def _fake_playwright(monkeypatch, result):
    """Stand in for the headless browser: fetch() imports
    fetch_with_playwright_fallback lazily, so patch it on its own module."""
    from apps.sources import playwright_fetch

    monkeypatch.setattr(playwright_fetch, "fetch_with_playwright_fallback", lambda *a, **k: result)


def test_a_waf_host_is_fetched_through_playwright_and_normalised(web, monkeypatch):
    html = "<html><body><h1>EU Blue Card</h1><p>You must earn €45,300.</p></body></html>"
    _fake_playwright(monkeypatch, (200, {"content-type": "text/html"}, html, WAF_URL))
    result = fetch.fetch(WAF_URL)
    # The real page text is normalised — not the content-type string. (If the
    # normalize() arguments were swapped, "EU Blue Card" would be absent.)
    assert "EU Blue Card" in result.text
    assert result.hash and not result.not_modified


def test_a_waf_host_304_short_circuits(web, monkeypatch):
    _fake_playwright(monkeypatch, (304, {}, "", WAF_URL))
    result = fetch.fetch(WAF_URL, etag='"abc"')
    assert result.not_modified and result.etag == '"abc"'


def test_a_waf_host_error_status_is_not_stored_as_content(web, monkeypatch):
    # A challenge/error page must raise, not be persisted as the document. (If
    # the status were hardcoded to 200, this would silently store "Access denied".)
    _fake_playwright(monkeypatch, (403, {"content-type": "text/html"}, "Access denied", WAF_URL))
    with pytest.raises(fetch.FetchFailed) as info:
        fetch.fetch(WAF_URL)
    assert info.value.status == 403


def test_is_suspect_content_flags_challenges_and_empties_not_short_content():
    assert normalize.is_suspect_content("")
    assert normalize.is_suspect_content("   \n ")
    assert normalize.is_suspect_content("Secure access verification. Verifying your browser.")
    assert normalize.is_suspect_content("Just a moment... Cloudflare is checking your browser")
    # Normalisation strips boilerplate, so real content can be very short.
    assert not normalize.is_suspect_content("Salary £41,700")


def test_a_challenge_page_is_never_stored_as_a_source_s_content(web, source):
    # A 200 whose body is a bot-wall must not become the source's text or a
    # baseline — it would poison the grounded Q&A — but it must be flagged.
    outcome = services.record_fetch(
        source.pk,
        text="Secure access verification. You are accessing this site. Please wait.",
        content_hash="deadbeef",
    )
    assert outcome == Source.Status.BLOCKED
    source.refresh_from_db()
    assert source.normalized_text == "" and source.content_hash == ""
    assert source.review_items.filter(kind=ReviewItem.Kind.ROBOTS_BLOCKED).exists()


def _wayback(url: str, *, snapshot_body: str, timestamp: str = "20260615000000"):
    """Point the fake internet at an Internet Archive snapshot of ``url``."""
    available = "https://archive.org/wayback/available?url=" + quote(url, safe="")
    snapshot_url = f"http://web.archive.org/web/{timestamp}/{url}"
    raw_url = f"https://web.archive.org/web/{timestamp}id_/{url}"
    payload = {
        "archived_snapshots": {"closest": {"available": True, "url": snapshot_url, "timestamp": timestamp}}
    }
    return {available: (200, json.dumps(payload)), raw_url: (200, snapshot_body)}


def test_a_bot_wall_page_falls_back_to_the_internet_archive(web):
    # The live page is a Radware challenge; the real content lives in the archive.
    web[URL] = (200, "Secure access verification. Verifying your browser before proceeding.")
    web.update(_wayback(URL, snapshot_body=page("<h1>Skilled Worker</h1><p>Earn £41,700.</p>")))
    result = fetch.fetch(URL)
    assert "Skilled Worker" in result.text
    assert "Secure access verification" not in result.text


def test_without_a_usable_archive_a_bot_wall_is_blocked_not_stored(web):
    web[URL] = (200, "Secure access verification. Verifying your browser before proceeding.")
    # No archive entries set, so the availability lookup 404s.
    with pytest.raises(fetch.FetchBlocked):
        fetch.fetch(URL)


# --- The freshness workflow ------------------------------------------------------


def test_the_first_fetch_records_a_baseline_and_verifies_nothing(web, source, fact):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    before = fact.recheck_after
    assert run_check(source) == {"outcome": "baseline"}
    source.refresh_from_db()
    fact.refresh_from_db()
    assert source.status == Source.Status.OK
    assert source.content_hash
    assert fact.recheck_after == before
    assert not ReviewItem.objects.exists()


def test_an_unchanged_page_reverifies_facts_once_a_person_has_verified_it(web, source, fact, researcher):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    services.verify_source(source.pk, user=researcher, note="Checked the salary table by hand.")
    age(fact)
    assert fact.is_stale

    assert run_check(source) == {"outcome": "unchanged"}
    fact.refresh_from_db()
    assert not fact.is_stale
    log = FreshnessLog.objects.filter(source=source, action=FreshnessLog.Action.UNCHANGED).get()
    assert log.facts_reverified == 1


def test_an_unchanged_page_never_verified_by_a_person_stays_unverified(web, source, fact):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    age(fact)
    assert run_check(source) == {"outcome": "unchanged"}
    fact.refresh_from_db()
    assert fact.is_stale


def test_a_change_opens_a_review_item_and_leaves_facts_to_age(web, source, fact, researcher):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    services.verify_source(source.pk, user=researcher, note="Initial check.")
    age(fact)

    web[URL] = (200, page("<p>Salary £43,000</p>"))
    assert run_check(source) == {"outcome": "changed"}
    item = ReviewItem.objects.get()
    assert item.kind == ReviewItem.Kind.CONTENT_CHANGED
    assert "-Salary £41,700" in item.diff and "+Salary £43,000" in item.diff
    assert item.due_at - item.detected_at == timedelta(hours=48)
    assert "1 facts cite" in item.detail
    fact.refresh_from_db()
    assert fact.is_stale
    assert Source.objects.get(pk=source.pk).status == Source.Status.CHANGED


def test_repeated_changes_before_review_are_one_item_diffed_from_the_baseline(web, source):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    web[URL] = (200, page("<p>Salary £43,000</p>"))
    run_check(source)
    web[URL] = (200, page("<p>Salary £44,500</p>"))
    run_check(source)

    item = ReviewItem.objects.get()
    assert "-Salary £41,700" in item.diff
    assert "+Salary £44,500" in item.diff
    assert "43,000" not in item.diff


def test_an_unreviewed_change_is_not_papered_over_by_the_next_identical_fetch(web, source, fact, researcher):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    services.verify_source(source.pk, user=researcher, note="Initial check.")
    web[URL] = (200, page("<p>Salary £43,000</p>"))
    run_check(source)
    age(fact)

    assert run_check(source) == {"outcome": "unchanged_pending_review"}
    fact.refresh_from_db()
    assert fact.is_stale


def test_a_304_counts_as_unchanged(web, source, fact, researcher):
    web[URL] = (200, page("<p>Salary £41,700</p>"), {"etag": '"v1"'})
    run_check(source)
    services.verify_source(source.pk, user=researcher, note="Initial check.")
    age(fact)
    web[URL] = (304, "")
    assert run_check(source) == {"outcome": "unchanged"}
    assert web.requests[-1][1]["If-None-Match"] == '"v1"'
    fact.refresh_from_db()
    assert not fact.is_stale


def test_the_per_host_rate_limit_makes_extra_fetches_wait(web, redis, settings):
    settings.SOURCES_RATE_LIMIT_ENABLED = True
    settings.SOURCES_REQUESTS_PER_SECOND_PER_HOST = 0.01
    web[URL] = (200, page("<p>x</p>"))
    fetch.fetch(URL)
    fetch.fetch(URL)  # the burst of two
    with pytest.raises(Waiting):
        fetch.fetch(URL)


def test_resolving_no_change_needed_reverifies_and_rebaselines(
    web, source, fact, researcher, django_capture_on_commit_callbacks
):
    web[URL] = (200, page("<p>Salary £41,700</p>"))
    run_check(source)
    web[URL] = (200, page("<p>Salary £41,700</p><p>New FAQ section</p>"))
    run_check(source)
    age(fact)
    item = ReviewItem.objects.get()

    with django_capture_on_commit_callbacks(execute=True):
        services.resolve(
            item.pk, user=researcher, resolution="no_change_needed", note="Only an FAQ was added."
        )
    item.refresh_from_db()
    fact.refresh_from_db()
    source.refresh_from_db()
    assert (item.status, item.resolved_by) == (ReviewItem.Status.NO_CHANGE_NEEDED, researcher)
    assert not fact.is_stale
    assert source.status == Source.Status.OK
    assert AuditLog.objects.filter(actor=researcher, metadata__resolution="no_change_needed").exists()

    # The new content is the baseline now: the next identical fetch is unchanged.
    assert run_check(source) == {"outcome": "unchanged"}


def test_a_drafted_rule_change_leaves_the_old_facts_to_age(web, source, fact, researcher):
    web[URL] = (200, page("<p>a</p>"))
    run_check(source)
    web[URL] = (200, page("<p>b</p>"))
    run_check(source)
    age(fact)
    services.resolve(
        ReviewItem.objects.get().pk, user=researcher, resolution="change_drafted", note="Rule 42 drafted."
    )
    fact.refresh_from_db()
    assert fact.is_stale


def test_a_resolution_needs_a_note_and_a_known_outcome(source, researcher):
    item = ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)
    with pytest.raises(ValueError):
        services.resolve(item.pk, user=researcher, resolution="no_change_needed", note="  ")
    with pytest.raises(ValueError):
        services.resolve(item.pk, user=researcher, resolution="approved", note="x")


def test_an_item_cannot_be_resolved_twice(source, researcher):
    item = ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)
    services.resolve(item.pk, user=researcher, resolution="dismissed", note="noise")
    with pytest.raises(services.ReviewConflict):
        services.resolve(item.pk, user=researcher, resolution="no_change_needed", note="again")


def test_manual_verification_is_refused_while_a_change_is_unreviewed(source, researcher):
    ReviewItem.objects.create(source=source, kind=ReviewItem.Kind.CONTENT_CHANGED)
    with pytest.raises(services.ReviewConflict):
        services.verify_source(source.pk, user=researcher, note="looks fine")


# --- Failures ---------------------------------------------------------------------


def test_a_flaky_fetch_retries_inside_the_task_and_counts_once(web, source):
    web[URL] = (503, "down")
    enqueued = taskq.enqueue("sources.check", {"source_id": str(source.pk)})
    assert execute(enqueued.id) == "retry"
    source.refresh_from_db()
    assert source.consecutive_failures == 0  # not counted until the last attempt

    for _ in range(3):
        TaskRun.objects.filter(pk=enqueued.id).update(not_before=ClockTimestamp())  # the queue's own clock
        execute(enqueued.id)
    task = TaskRun.objects.get(pk=enqueued.id)
    assert task.state == TaskRun.State.SUCCEEDED
    assert task.result == {"outcome": Source.Status.FAILING}
    source.refresh_from_db()
    assert source.consecutive_failures == 1
    assert not ReviewItem.objects.exists()


def test_three_failed_days_open_a_review_and_a_success_closes_it(web, source):
    for _ in range(3):
        services.record_failure(source.pk, "HTTP 503")
    item = ReviewItem.objects.get()
    assert item.kind == ReviewItem.Kind.FETCH_FAILING

    web[URL] = (200, page("<p>back</p>"))
    run_check(source)
    item.refresh_from_db()
    assert item.status == ReviewItem.Status.DISMISSED
    assert Source.objects.get(pk=source.pk).consecutive_failures == 0


def test_a_robots_block_opens_a_review_straight_away(web, source):
    web["https://www.gov.uk/robots.txt"] = (200, "User-agent: *\nDisallow: /")
    assert run_check(source) == {"outcome": Source.Status.BLOCKED}
    assert ReviewItem.objects.get().kind == ReviewItem.Kind.ROBOTS_BLOCKED


def test_an_inactive_source_is_not_fetched(web, source):
    source.is_active = False
    source.save()
    assert run_check(source) == {"outcome": "inactive"}
    assert web.requests == []


# --- Scheduling and reporting ------------------------------------------------------


def test_only_due_sources_are_scheduled_and_never_twice(source):
    fresh = Source.objects.create(
        name="Fresh", url="https://example.gov/fresh", last_fetched_at=timezone.now()
    )
    Source.objects.create(name="Unwatched", url="https://example.gov/unwatched", watch=False)

    assert services.schedule_due_checks() == 1
    assert services.schedule_due_checks() == 0  # already in flight
    task = TaskRun.objects.get()
    assert task.payload == {"source_id": str(source.pk)}
    assert task.queue == "ingest"
    assert not TaskRun.objects.filter(payload__source_id=str(fresh.pk)).exists()


def test_the_freshness_report_counts_by_country(source, fact, researcher):
    other = Source.objects.create(name="IND", url="https://ind.nl/x", country="NL")
    Fact.objects.create(source=other, key="nl.hsm.30_plus", label="HSM 30+", value=5942, unit="EUR")
    ReviewItem.objects.create(
        source=other, kind=ReviewItem.Kind.CONTENT_CHANGED, detected_at=timezone.now() - timedelta(days=3)
    )
    report = {row["country"]: row for row in services.freshness_report()}
    assert report["GB"]["facts"] == 1 and report["GB"]["stale"] == 1 and report["GB"]["fresh_percent"] == 0.0
    assert report["NL"]["fresh_percent"] == 100.0
    assert report["NL"]["reviews_overdue"] == 1


def test_sourced_models_derive_recheck_after_from_the_source(source):
    source.freshness_days = 14
    source.save()
    fresh = Fact.objects.create(source=source, key="a", label="a", value=1)
    assert fresh.recheck_after - fresh.verified_at == timedelta(days=14)
    assert list(Fact.objects.fresh()) == [fresh]
    assert list(Fact.objects.stale()) == []


def test_the_seed_command_is_idempotent():
    call_command("seed_sources")
    count = Source.objects.count()
    call_command("seed_sources")
    assert Source.objects.count() == count > 10


# --- FX -----------------------------------------------------------------------------


@pytest.fixture
def rates(source):
    FxRate.objects.create(
        source=source, base="EUR", kind="official", rate=Decimal("1500"), as_of=date(2026, 9, 20)
    )
    FxRate.objects.create(
        source=source, base="EUR", kind="card", rate=Decimal("1600"), as_of=date(2026, 9, 1)
    )
    FxRate.objects.create(
        source=source, base="EUR", kind="card", rate=Decimal("1612.5"), as_of=date(2026, 9, 22)
    )


def test_conversion_uses_the_latest_card_rate_first(rates):
    converted = fx.convert("11904", "eur")
    assert converted.kind == "card"
    assert converted.rate == Decimal("1612.5")
    assert converted.converted == Decimal("19195200")
    assert converted.as_of == date(2026, 9, 22)
    assert converted.source_name == "UK Skilled Worker visa"


def test_a_kind_can_be_asked_for(rates):
    assert fx.convert(1, "EUR", kind="official").rate == Decimal("1500")


def test_missing_rates_and_same_currency_are_errors(rates):
    with pytest.raises(fx.NoRate):
        fx.convert(1, "CHF")
    with pytest.raises(ValueError):
        fx.convert(1, "NGN")
