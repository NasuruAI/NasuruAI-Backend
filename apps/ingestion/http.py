"""A polite JSON client for job sources.

Same manners as the change-watch (apps.sources.fetch): an honest User-Agent,
a per-host token bucket and circuit breaker in Redis, and errors classified
for the job queue. ATS board APIs are public by design; we still poll gently
and cache nothing we don't need.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings

from apps.taskq.errors import PermanentTaskError, TransientTaskError


class NotFound(PermanentTaskError):
    """The board or endpoint doesn't exist (404/410)."""


class SourceFailed(TransientTaskError):
    """A failure worth retrying later."""


def user_agent() -> str:
    return getattr(
        settings, "INGESTION_USER_AGENT", "NasuruAI-jobs/1.0 (+https://nasuru.com/ai/trust; data@nasuru.com)"
    )


def http_get_json(url: str, params: dict | None, headers: dict, timeout: float):
    """The only line that touches the network. Tests replace this function.
    Returns ``(status_code, headers, parsed_json_or_None)``."""
    import requests

    response = requests.get(url, params=params, headers=headers, timeout=timeout)
    try:
        body = response.json()
    except ValueError:
        body = None
    return response.status_code, {k.lower(): v for k, v in response.headers.items()}, body


def _limits(host: str):
    if not getattr(settings, "INGESTION_RATE_LIMIT_ENABLED", True):
        return None, None
    from apps.taskq.ratelimit import CircuitBreaker, TokenBucket

    rate = getattr(settings, "INGESTION_REQUESTS_PER_SECOND_PER_HOST", 1.0)
    return TokenBucket(f"ingest:{host}", rate=rate, burst=3), CircuitBreaker(
        f"ingest:{host}", threshold=5, open_seconds=600
    )


def get_json(url: str, params: dict | None = None):
    host = urlsplit(url).netloc.lower()
    bucket, breaker = _limits(host)
    if breaker is not None:
        breaker.check()
        bucket.take_or_wait()
    try:
        status, headers, body = http_get_json(
            url,
            params,
            {"User-Agent": user_agent(), "Accept": "application/json"},
            getattr(settings, "INGESTION_TIMEOUT_SECONDS", 30),
        )
    except Exception as exc:  # noqa: BLE001 - every network library's errors are transient here
        if breaker is not None:
            breaker.record_failure()
        raise SourceFailed(f"Network error from {host}: {type(exc).__name__}") from exc

    if status in (404, 410):
        raise NotFound(f"{url} returned {status}")
    if status >= 400 or body is None:
        if breaker is not None and (status >= 500 or status == 429):
            breaker.record_failure()
        retry_after = None
        try:
            retry_after = float(headers.get("retry-after", ""))
        except ValueError:
            pass
        raise SourceFailed(f"HTTP {status} from {host}", retry_after=retry_after)
    if breaker is not None:
        breaker.record_success()
    return body
