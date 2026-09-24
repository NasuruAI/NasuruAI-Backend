"""How old is the domain an offer came from? Asked of RDAP, the registries'
public successor to WHOIS, and cached.

Scam offers often come from a domain registered weeks ago to look like a real
company ("acme-careers-uk.com"). A domain under six months old is a red flag
(principles A8), not proof.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.ingestion import http as ingest_http

from .models import DomainRecord

RDAP_URL = "https://rdap.org/domain/{domain}"
YOUNG = timedelta(days=183)
CACHE_FOR = timedelta(days=30)

#: Webmail providers: anyone can open an address there in a minute.
FREE_MAIL = {
    "gmail.com",
    "googlemail.com",
    "yahoo.com",
    "yahoo.co.uk",
    "ymail.com",
    "hotmail.com",
    "hotmail.co.uk",
    "outlook.com",
    "live.com",
    "msn.com",
    "aol.com",
    "icloud.com",
    "me.com",
    "proton.me",
    "protonmail.com",
    "mail.com",
    "gmx.com",
    "gmx.de",
    "web.de",
    "yandex.com",
    "zoho.com",
}
#: Second-level suffixes under which the registrable domain has three labels.
_SECOND_LEVEL = {
    "co.uk",
    "org.uk",
    "ac.uk",
    "gov.uk",
    "ltd.uk",
    "plc.uk",
    "me.uk",
    "com.ng",
    "org.ng",
    "gov.ng",
    "edu.ng",
    "co.za",
    "com.gh",
    "co.ke",
    "com.au",
    "co.nz",
    "co.in",
    "com.br",
    "co.jp",
}


def registrable(domain: str) -> str:
    """``mail.acme.co.uk`` → ``acme.co.uk``; ``careers.acme.com`` → ``acme.com``."""
    labels = domain.lower().strip(".").split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _registered_at(body: dict) -> datetime | None:
    for event in body.get("events") or []:
        if event.get("eventAction") == "registration" and event.get("eventDate"):
            return parse_datetime(event["eventDate"])
    return None


def lookup(domain: str) -> DomainRecord:
    """The cached record for ``domain``'s registrable part, refreshed when older
    than 30 days. A failed lookup is recorded as ``failed``, not raised; only a
    rate-limit wait (:class:`apps.taskq.errors.Waiting`) reaches the task."""
    domain = registrable(domain)
    now = timezone.now()
    cached = DomainRecord.objects.filter(domain=domain).first()
    if (
        cached is not None
        and cached.status != DomainRecord.Status.FAILED
        and cached.checked_at > now - CACHE_FOR
    ):
        return cached
    try:
        body = ingest_http.get_json(RDAP_URL.format(domain=domain))
        status, registered = DomainRecord.Status.FOUND, _registered_at(body)
    except ingest_http.NotFound:
        status, registered = DomainRecord.Status.NOT_FOUND, None
    except ingest_http.SourceFailed:
        status, registered = DomainRecord.Status.FAILED, None
    record, _ = DomainRecord.objects.update_or_create(
        domain=domain, defaults={"status": status, "registered_at": registered, "checked_at": now}
    )
    return record
