"""Builders for the jobs tests: feeds, postings, published salary rules, registers."""

from datetime import date
from decimal import Decimal

from django.utils import timezone

from apps.ingestion.models import Feed, RawPosting
from apps.jobs import services
from apps.jobs.models import SponsorRegisterEntry
from apps.rules.models import Route, RuleVersion
from apps.sources.models import Source

SALARY_LOGIC = {">=": [{"var": "offer.salary"}, {"var": "$value"}]}


def settle(rounds: int = 20) -> None:
    """Run the queue until nothing is left, fast-forwarding tasks that chose to
    wait (``Waiting``: e.g. a build waiting for the shared form read) or are
    backing off before a retry."""
    from apps.taskq import api as taskq
    from apps.taskq.models import ClockTimestamp, TaskRun

    for _ in range(rounds):
        taskq.drain()
        waiting = TaskRun.objects.filter(
            state__in=[TaskRun.State.PENDING, TaskRun.State.FAILED, TaskRun.State.DISPATCHED],
            not_before__gt=ClockTimestamp(),
        )
        if not waiting.update(not_before=ClockTimestamp()):
            return


def make_feed(provider="greenhouse", identifier="acme", **extra) -> Feed:
    return Feed.objects.get_or_create(provider=provider, identifier=identifier, defaults=extra)[0]


def make_posting(
    feed: Feed, external_id="1", *, title="Data Analyst", company="Acme Ltd", countries=("GB",), **extra
) -> RawPosting:
    now = timezone.now()
    fields = {
        "location_text": "London, United Kingdom",
        "description_text": "Join our data team. You will use SQL and Python every day.",
        "apply_url": "https://boards.greenhouse.io/acme/jobs/1",
        "posted_at": now,
        "salary_min": Decimal("45000"),
        "salary_currency": "GBP",
        "salary_period": "year",
        **extra,
    }
    return RawPosting.objects.create(
        feed=feed,
        external_id=external_id,
        title=title,
        company=company,
        countries=list(countries),
        content_hash=external_id,
        first_seen_at=now,
        last_seen_at=now,
        **fields,
    )


def gov_source(url="https://www.gov.uk/skilled-worker-visa", country="GB", **extra) -> Source:
    return Source.objects.get_or_create(url=url, defaults={"name": url, "country": country, **extra})[0]


def salary_rules(approver) -> None:
    """The GB Skilled Worker and German Blue Card salary groups, published."""
    for code, country, name, rules, currency in (
        (
            "gb-skilled-worker",
            "GB",
            "Skilled Worker visa",
            [("salary_general", 41700), ("salary_new_entrant", 33400)],
            "GBP",
        ),
        (
            "de-blue-card",
            "DE",
            "EU Blue Card",
            [("salary_general", 50700), ("salary_shortage", 45934.2)],
            "EUR",
        ),
    ):
        route = Route.objects.create(code=code, country=country, name=name, family="work")
        source = gov_source(f"https://example.gov/{code}", country)
        for key, value in rules:
            RuleVersion.objects.create(
                route=route,
                key=key,
                group="salary",
                description=key,
                logic=SALARY_LOGIC,
                value=value,
                unit=currency,
                gap_text="",
                status="published",
                effective_from=date(2025, 1, 1),
                source=source,
                drafted_by=approver,
                approved_by=approver,
            )


def uk_register(*names, routes=("Skilled Worker",)) -> None:
    source = gov_source(
        "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers", kind="registry"
    )
    rows = [
        {"organisation_name": name, "town": "London", "rating": "Worker (A rating)", "routes": list(routes)}
        for name in names
    ]
    services.import_register(SponsorRegisterEntry.Register.UK_WORKERS, rows, source)
