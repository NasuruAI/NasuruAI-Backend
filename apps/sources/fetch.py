"""Fetching a source politely (docs/nasuru-ai/architecture.md §10).

* robots.txt is honoured, cached per host for a day.
* Requests carry an honest User-Agent with a contact address.
* Conditional GET (ETag / Last-Modified), so an unchanged page costs the
  publisher a 304 instead of the whole document.
* A per-host token bucket and circuit breaker (apps.taskq.ratelimit): we never
  hammer a government site, and a site that is down stops costing us retries.
* For JavaScript-heavy sites (WAF-protected), uses Playwright with stealth mode.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

from django.conf import settings
from django.core.cache import cache

from apps.core import netguard
from apps.taskq.errors import PermanentTaskError, TransientTaskError

from . import normalize

logger = logging.getLogger(__name__)

# Hosts that need Playwright rendering (WAF-protected, JavaScript-heavy)
PLAYWRIGHT_HOSTS = {
    "www.make-it-in-germany.com",
    "www.bundesregierung.de",
    "www.auswaertiges-amt.de",
    # Add more as needed
}


def user_agent() -> str:
    return getattr(
        settings,
        "SOURCES_USER_AGENT",
        "NasuruAI-freshness/1.0 (+https://nasuru.com/ai/trust; data@nasuru.com)",
    )


@dataclass
class HttpResponse:
    status: int
    headers: dict = field(default_factory=dict)
    text: str = ""


class FetchBlocked(PermanentTaskError):
    """robots.txt disallows us, or the URL is unsafe to fetch. Never retried;
    a researcher decides."""


class FetchFailed(TransientTaskError):
    """The fetch failed in a way worth retrying later."""

    def __init__(self, message: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(message, retry_after=retry_after)
        self.status = status


@dataclass
class Fetched:
    not_modified: bool
    text: str = ""
    hash: str = ""
    etag: str = ""
    last_modified: str = ""


def http_get(url: str, headers: dict, timeout: float) -> HttpResponse:
    """The only line that touches the network. Tests replace this function.

    Source URLs are typed in by staff, so the fetch goes through the SSRF
    guard: public addresses only, every redirect re-checked, size capped."""
    status, response_headers, text, _final = netguard.get(url, headers=headers, timeout=timeout)
    return HttpResponse(status=status, headers=response_headers, text=text)


def robots_allows(url: str) -> bool:
    parts = urlsplit(url)
    host_root = f"{parts.scheme}://{parts.netloc}"
    cache_key = f"sources:robots:{parts.netloc}"
    rules = cache.get(cache_key)
    if rules is None:
        try:
            response = http_get(f"{host_root}/robots.txt", {"User-Agent": user_agent()}, timeout=10)
            # No robots.txt (404) means no restrictions; an error page is not rules.
            rules = response.text if response.status == 200 else ""
        except Exception:  # noqa: BLE001 - robots unreachable: fall back to the standard default
            rules = ""
        cache.set(cache_key, rules, 24 * 60 * 60)
    parser = RobotFileParser()
    parser.parse(rules.splitlines())
    return parser.can_fetch(user_agent(), url)


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _limits(host: str):
    """Per-host politeness, or None when disabled (tests without Redis)."""
    if not getattr(settings, "SOURCES_RATE_LIMIT_ENABLED", True):
        return None, None
    from apps.taskq.ratelimit import CircuitBreaker, TokenBucket

    rate = getattr(settings, "SOURCES_REQUESTS_PER_SECOND_PER_HOST", 0.5)
    return (
        TokenBucket(f"fetch:{host}", rate=rate, burst=2),
        CircuitBreaker(f"fetch:{host}", threshold=5, open_seconds=900),
    )


def fetch(url: str, *, etag: str = "", last_modified: str = "") -> Fetched:
    """Fetch and normalise ``url``. Raises :class:`FetchBlocked` or
    :class:`FetchFailed`; rate limits raise :class:`apps.taskq.errors.Waiting`.

    For JavaScript-heavy sites (WAF-protected), uses Playwright with stealth mode.
    """
    if not robots_allows(url):
        raise FetchBlocked(f"robots.txt disallows {url}")

    bucket, breaker = _limits(_host(url))
    if breaker is not None:
        breaker.check()
        bucket.take_or_wait()

    host = _host(url)

    # Use Playwright for known WAF-protected hosts
    if host in PLAYWRIGHT_HOSTS:
        logger.info("Using Playwright fetcher for %s", host)
        try:
            from .playwright_fetch import fetch_with_playwright_fallback

            status, headers, text, final_url = fetch_with_playwright_fallback(
                url, etag=etag, last_modified=last_modified
            )

            if status == 304:
                return Fetched(not_modified=True, etag=etag, last_modified=last_modified)

            if status >= 400:
                raise FetchFailed(f"HTTP {status} from {url}", status=status)

            text = normalize.normalize(text, headers.get("content-type", ""))
            return Fetched(
                not_modified=False,
                text=text,
                hash=normalize.content_hash(text),
                etag=headers.get("etag", ""),
                last_modified=headers.get("last-modified", ""),
            )
        except (FetchFailed, FetchBlocked):
            # An HTTP status we deliberately raised (e.g. a 403 challenge page):
            # let it through with its status intact, don't mask it as a generic
            # browser failure.
            raise
        except Exception as exc:
            logger.exception("Playwright fetch failed for %s: %s", url, exc)
            raise FetchFailed(f"Playwright fetch failed for {url}: {type(exc).__name__}") from exc

    # Standard fetch for regular hosts. The token bucket and circuit breaker
    # were already consumed once above (they gate every host), so don't take
    # from them again here.
    headers = {"User-Agent": user_agent(), "Accept": "text/html,application/json,text/csv;q=0.9,*/*;q=0.5"}
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    timeout = getattr(settings, "SOURCES_FETCH_TIMEOUT_SECONDS", 30)
    try:
        response = http_get(url, headers, timeout)
    except netguard.UnsafeURL as exc:
        # Not a network hiccup: retrying would fetch the same unsafe place.
        raise FetchBlocked(f"Refused to fetch {url}: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - network errors of every library are transient here
        if breaker is not None:
            breaker.record_failure()
        raise FetchFailed(f"Network error fetching {url}: {type(exc).__name__}") from exc

    if response.status == 304:
        if breaker is not None:
            breaker.record_success()
        return Fetched(not_modified=True, etag=etag, last_modified=last_modified)

    if response.status >= 400:
        if breaker is not None and (response.status >= 500 or response.status == 429):
            breaker.record_failure()
        retry_after = None
        try:
            retry_after = float(response.headers.get("retry-after", ""))
        except ValueError:
            pass
        raise FetchFailed(
            f"HTTP {response.status} from {url}",
            status=response.status,
            retry_after=retry_after,
        )

    if breaker is not None:
        breaker.record_success()
    text = normalize.normalize(response.text, response.headers.get("content-type", ""))
    return Fetched(
        not_modified=False,
        text=text,
        hash=normalize.content_hash(text),
        etag=response.headers.get("etag", ""),
        last_modified=response.headers.get("last-modified", ""),
    )
