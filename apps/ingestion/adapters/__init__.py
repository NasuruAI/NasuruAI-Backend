"""One adapter per provider: fetch a feed, return postings in the common shape.

Each adapter returns ``(postings, dropped)``. An item that can't be read (no id,
no title) is counted in ``dropped`` and skipped; it never fails the whole poll.
"""

from __future__ import annotations

from django.conf import settings

from .. import http
from ..normalize import (
    Posting,
    clean_html,
    detect_countries,
    html_to_text,
    looks_remote,
    parse_datetime,
    to_decimal,
)

_PERIODS = {
    "1 YEAR": "year",
    "YEAR": "year",
    "per-year-salary": "year",
    "yearly": "year",
    "annual": "year",
    "1 MONTH": "month",
    "MONTH": "month",
    "per-month-salary": "month",
    "monthly": "month",
    "1 HOUR": "hour",
    "HOUR": "hour",
    "per-hour-wage": "hour",
    "hourly": "hour",
    "1 DAY": "day",
    "DAY": "day",
    "per-day-wage": "day",
    "daily": "day",
}


def _str(value) -> str:
    return "" if value is None else str(value).strip()


def greenhouse(feed) -> tuple[list[Posting], int]:
    body = http.get_json(
        f"https://boards-api.greenhouse.io/v1/boards/{feed.identifier}/jobs", {"content": "true"}
    )
    postings, dropped = [], 0
    for item in (body or {}).get("jobs", []):
        if not item.get("id") or not item.get("title"):
            dropped += 1
            continue
        location = _str((item.get("location") or {}).get("name"))
        offices = ", ".join(_str(o.get("name")) for o in item.get("offices") or [])
        content = item.get("content") or ""
        postings.append(
            Posting(
                external_id=_str(item["id"]),
                title=_str(item["title"])[:300],
                company=feed.employer_name or feed.identifier,
                location_text=location[:500],
                countries=detect_countries(location, offices),
                remote=looks_remote(location),
                department=", ".join(_str(d.get("name")) for d in item.get("departments") or [])[:200],
                description_html=clean_html(content),
                description_text=html_to_text(content),
                apply_url=_str(item.get("absolute_url")),
                listing_url=_str(item.get("absolute_url")),
                posted_at=parse_datetime(item.get("first_published") or item.get("updated_at")),
            )
        )
    return postings, dropped


def lever(feed) -> tuple[list[Posting], int]:
    body = http.get_json(f"https://api.lever.co/v0/postings/{feed.identifier}", {"mode": "json"})
    postings, dropped = [], 0
    for item in body if isinstance(body, list) else []:
        if not item.get("id") or not item.get("text"):
            dropped += 1
            continue
        categories = item.get("categories") or {}
        locations = categories.get("allLocations") or [categories.get("location")]
        location = ", ".join(_str(loc) for loc in locations if loc)
        salary = item.get("salaryRange") or {}
        workplace = _str(item.get("workplaceType")).lower()
        postings.append(
            Posting(
                external_id=_str(item["id"]),
                title=_str(item["text"])[:300],
                company=feed.employer_name or feed.identifier,
                location_text=location[:500],
                countries=detect_countries(location, _str(item.get("country"))),
                remote=True
                if workplace == "remote"
                else (False if workplace == "onsite" else looks_remote(location)),
                employment_type=_str(categories.get("commitment"))[:40],
                department=_str(categories.get("team") or categories.get("department"))[:200],
                description_html=clean_html(item.get("description")),
                description_text=_str(item.get("descriptionPlain")) or html_to_text(item.get("description")),
                apply_url=_str(item.get("applyUrl")),
                listing_url=_str(item.get("hostedUrl")),
                posted_at=parse_datetime(item.get("createdAt")),
                salary_min=to_decimal(salary.get("min")),
                salary_max=to_decimal(salary.get("max")),
                salary_currency=_str(salary.get("currency")).upper()[:3],
                salary_period=_PERIODS.get(_str(salary.get("interval")), ""),
            )
        )
    return postings, dropped


def ashby(feed) -> tuple[list[Posting], int]:
    body = http.get_json(
        f"https://api.ashbyhq.com/posting-api/job-board/{feed.identifier}", {"includeCompensation": "true"}
    )
    postings, dropped = [], 0
    for item in (body or {}).get("jobs", []):
        if not item.get("id") or not item.get("title"):
            dropped += 1
            continue
        secondary = [_str(loc.get("location")) for loc in item.get("secondaryLocations") or []]
        location = ", ".join([_str(item.get("location")), *secondary]).strip(", ")
        address_country = _str(((item.get("address") or {}).get("postalAddress") or {}).get("addressCountry"))
        salary: dict = next(
            (
                c
                for c in ((item.get("compensation") or {}).get("summaryComponents") or [])
                if c.get("compensationType") == "Salary"
            ),
            {},
        )
        postings.append(
            Posting(
                external_id=_str(item["id"]),
                title=_str(item["title"])[:300],
                company=feed.employer_name or feed.identifier,
                location_text=location[:500],
                countries=detect_countries(location, address_country),
                remote=bool(item.get("isRemote"))
                if item.get("isRemote") is not None
                else looks_remote(location),
                employment_type=_str(item.get("employmentType"))[:40],
                department=_str(item.get("department") or item.get("team"))[:200],
                description_html=clean_html(item.get("descriptionHtml")),
                description_text=_str(item.get("descriptionPlain"))
                or html_to_text(item.get("descriptionHtml")),
                apply_url=_str(item.get("applyUrl") or item.get("jobUrl")),
                listing_url=_str(item.get("jobUrl")),
                posted_at=parse_datetime(item.get("publishedAt")),
                salary_min=to_decimal(salary.get("minValue")),
                salary_max=to_decimal(salary.get("maxValue")),
                salary_currency=_str(salary.get("currencyCode")).upper()[:3],
                salary_period=_PERIODS.get(_str(salary.get("interval")), ""),
            )
        )
    return postings, dropped


ADZUNA_MAX_PAGES = 5


def adzuna(feed) -> tuple[list[Posting], int]:
    """A saved search: ``params`` holds country, what, where. Adzuna's
    predicted salaries are kept but flagged, never used for a visa check."""
    app_id = getattr(settings, "ADZUNA_APP_ID", "")
    app_key = getattr(settings, "ADZUNA_APP_KEY", "")
    if not app_id or not app_key:
        raise http.NotFound("Adzuna credentials are not configured (ADZUNA_APP_ID, ADZUNA_APP_KEY).")
    country = _str(feed.params.get("country") or feed.country_hint).lower() or "gb"
    postings, dropped = [], 0
    for page in range(1, ADZUNA_MAX_PAGES + 1):
        params = {
            "app_id": app_id,
            "app_key": app_key,
            "results_per_page": 50,
            "content-type": "application/json",
        }
        for key in ("what", "where", "category"):
            if feed.params.get(key):
                params[key] = feed.params[key]
        body = http.get_json(f"https://api.adzuna.com/v1/api/jobs/{country}/search/{page}", params)
        results = (body or {}).get("results", [])
        for item in results:
            if not item.get("id") or not item.get("title"):
                dropped += 1
                continue
            location = _str((item.get("location") or {}).get("display_name"))
            description = _str(item.get("description"))
            postings.append(
                Posting(
                    external_id=_str(item["id"]),
                    title=html_to_text(item["title"])[:300],
                    company=_str((item.get("company") or {}).get("display_name"))[:200] or "Unknown employer",
                    location_text=location[:500],
                    countries=detect_countries(location) or [country.upper()],
                    remote=looks_remote(location, item.get("title")),
                    employment_type=_str(item.get("contract_time"))[:40],
                    description_text=description,
                    apply_url=_str(item.get("redirect_url")),
                    listing_url=_str(item.get("redirect_url")),
                    posted_at=parse_datetime(item.get("created")),
                    salary_min=to_decimal(item.get("salary_min")),
                    salary_max=to_decimal(item.get("salary_max")),
                    salary_currency={
                        "gb": "GBP",
                        "de": "EUR",
                        "nl": "EUR",
                        "ie": "EUR",
                        "ca": "CAD",
                        "us": "USD",
                        "ch": "CHF",
                    }.get(country, ""),
                    salary_period="year" if item.get("salary_min") else "",
                    salary_is_estimate=_str(item.get("salary_is_predicted")) == "1",
                )
            )
        if len(results) < 50:
            break
    return postings, dropped


ADAPTERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "adzuna": adzuna}
