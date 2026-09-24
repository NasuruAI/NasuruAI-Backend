"""Is the company real? Asked of the official company register.

Only the UK register (Companies House) has a free public API; it is used when
``COMPANIES_HOUSE_API_KEY`` is set. Elsewhere, and without a key, the answer
stays *unknown* and the sponsor registers speak for the company instead.
"""

from __future__ import annotations

from dataclasses import dataclass

from django.conf import settings

from apps.ingestion import http as ingest_http

from .normalize import normalize_name

SEARCH_URL = "https://api.company-information.service.gov.uk/search/companies"
_ACTIVE = {"active", "open"}


@dataclass(frozen=True)
class Registration:
    status: str  # "active", "inactive" or "not_found"
    name: str = ""
    number: str = ""


def http_search(query: str, api_key: str, timeout: float):
    """The only line that touches the network. Tests replace this function.
    Returns ``(status_code, parsed_json_or_None)``."""
    import requests

    response = requests.get(
        SEARCH_URL,
        params={"q": query, "items_per_page": "10"},
        auth=(api_key, ""),
        timeout=timeout,
        headers={"User-Agent": ingest_http.user_agent()},
    )
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def enabled_for(country: str) -> bool:
    return country == "GB" and bool(getattr(settings, "COMPANIES_HOUSE_API_KEY", ""))


def lookup(name: str, country: str) -> Registration | None:
    """``None`` when we can't ask (no register for the country, or no key).
    Raises :class:`apps.ingestion.http.SourceFailed` when the register is down."""
    if not enabled_for(country):
        return None
    status, body = http_search(
        name, settings.COMPANIES_HOUSE_API_KEY, getattr(settings, "INGESTION_TIMEOUT_SECONDS", 30)
    )
    if status == 429 or status >= 500 or body is None:
        raise ingest_http.SourceFailed(f"Companies House answered {status}.")
    if status >= 400:
        raise ingest_http.SourceFailed(f"Companies House refused the request ({status}).")
    wanted = normalize_name(name)
    matches = [item for item in body.get("items") or [] if normalize_name(item.get("title", "")) == wanted]
    if not matches:
        return Registration("not_found")
    # Several companies can share a name once legal words are dropped; one
    # active match is enough to say the organisation is real.
    active = [item for item in matches if (item.get("company_status") or "").lower() in _ACTIVE]
    best = (active or matches)[0]
    return Registration(
        "active" if active else "inactive",
        best.get("title", "")[:200],
        str(best.get("company_number", ""))[:40],
    )
