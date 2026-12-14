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

import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit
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
    # (absolute URL, anchor text) for every link on the page, when it is HTML.
    # Used by discovery to follow a route guide out to its official detail pages;
    # ordinary fetches ignore it.
    links: list[tuple[str, str]] = field(default_factory=list)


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


# When the live site is actively blocking us (a WAF challenge, a 403/451), the
# Internet Archive holds a copy of the real page and is not bot-protected. The
# content is as of the snapshot date, not live, but the official page's own words
# are what the grounded Q&A needs — far better than a challenge stub, and a
# researcher is still asked to confirm. Disable with SOURCES_WAYBACK_FALLBACK=False.
WAYBACK_AVAILABILITY = "https://archive.org/wayback/available?url="


def _fetch_via_wayback(url: str) -> Fetched | None:
    """The latest Internet Archive snapshot of ``url``, or None if none is usable."""
    if not getattr(settings, "SOURCES_WAYBACK_FALLBACK", True):
        return None
    timeout = getattr(settings, "SOURCES_FETCH_TIMEOUT_SECONDS", 30)
    try:
        lookup = http_get(
            WAYBACK_AVAILABILITY + quote(url, safe=""), {"User-Agent": user_agent()}, timeout=20
        )
        if lookup.status != 200:
            return None
        snapshot = (json.loads(lookup.text).get("archived_snapshots") or {}).get("closest") or {}
    except Exception as exc:  # noqa: BLE001 - the archive lookup is best-effort
        logger.warning("Wayback lookup failed for %s: %s", url, exc)
        return None

    if not snapshot.get("available") or not snapshot.get("url"):
        return None
    # The "id_" modifier after the timestamp returns the original page bytes
    # without the Archive's injected toolbar, so extraction sees the real page.
    snap_url = snapshot["url"].replace("http://", "https://", 1)
    raw_url = re.sub(r"(/web/\d+)/", r"\1id_/", snap_url, count=1)
    try:
        response = http_get(raw_url, {"User-Agent": user_agent()}, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - the archive fetch is best-effort
        logger.warning("Wayback snapshot fetch failed for %s: %s", raw_url, exc)
        return None
    if response.status != 200 or not response.text:
        return None
    raw = response.text
    text = normalize.normalize(raw, response.headers.get("content-type", "text/html"))
    if normalize.is_suspect_content(text):
        return None
    logger.info("Served %s from the Internet Archive snapshot %s", url, snapshot.get("timestamp"))
    return Fetched(
        not_modified=False,
        text=text,
        hash=normalize.content_hash(text),
        links=normalize.extract_links(raw, url),
    )


def fetch(url: str, *, etag: str = "", last_modified: str = "") -> Fetched:
    """Fetch and normalise ``url``. Raises :class:`FetchBlocked` or
    :class:`FetchFailed`; rate limits raise :class:`apps.taskq.errors.Waiting`.

    The live site is tried first (Playwright for the WAF-protected hosts). When it
    is actively blocking us — a 403/451, or a 200 whose body is a bot-protection
    page — we fall back to the Internet Archive's snapshot, so the knowledge base
    gets the real content instead of a challenge stub.
    """
    try:
        result = _fetch_primary(url, etag=etag, last_modified=last_modified)
    except FetchBlocked:
        raise  # robots.txt / unsafe URL: not permitted to read it at all.
    except FetchFailed as exc:
        if exc.status in (403, 451):
            archived = _fetch_via_wayback(url)
            if archived is not None:
                return archived
        raise

    if not result.not_modified and normalize.is_suspect_content(result.text):
        archived = _fetch_via_wayback(url)
        if archived is not None:
            return archived
        raise FetchBlocked(
            f"{url} returned a bot-protection or empty page and no usable archive snapshot exists."
        )
    return result


def _fetch_primary(url: str, *, etag: str = "", last_modified: str = "") -> Fetched:
    """Fetch and normalise ``url`` directly from the live site. Raises
    :class:`FetchBlocked` or :class:`FetchFailed`; rate limits raise
    :class:`apps.taskq.errors.Waiting`.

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

            raw = text
            text = normalize.normalize(raw, headers.get("content-type", ""))
            return Fetched(
                not_modified=False,
                text=text,
                hash=normalize.content_hash(text),
                etag=headers.get("etag", ""),
                last_modified=headers.get("last-modified", ""),
                links=normalize.extract_links(raw, final_url or url),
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
    raw = response.text
    text = normalize.normalize(raw, response.headers.get("content-type", ""))
    return Fetched(
        not_modified=False,
        text=text,
        hash=normalize.content_hash(text),
        etag=response.headers.get("etag", ""),
        last_modified=response.headers.get("last-modified", ""),
        links=normalize.extract_links(raw, url),
    )
