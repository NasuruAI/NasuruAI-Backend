"""Keep each route's Q&A corpus current without anyone curating it.

The grounded Q&A can only answer a route question from that route's official
pages (:mod:`apps.guidance.ask`). A guide page — "Make it in Germany", a GOV.UK
start page, an IRCC landing page — is mostly a hub: it links out to the detail
pages that actually answer the hard questions (family reunification, recognition
of qualifications, a second authority's requirements). Discovery follows those
links and adds the official, on-topic ones to ``route.reference_sources``, so
the corpus grows to match what candidates ask. It runs daily and fully
automatically; the change-watch then fetches and keeps each added page fresh.

Two guardrails keep it from dragging in junk:

* **Official only.** We follow a link only to a host we already trust — one that
  an active :class:`~apps.sources.models.Source` already lives on — or to a
  government/EU domain suffix. A guide's link to a newspaper or a forum is dropped.
* **On-topic only.** The URL or its anchor text must carry immigration
  vocabulary. A guide's link to its own cookie policy or press office is dropped.

What survives is capped per guide, so one hub page can add a handful of detail
pages, not a hundred.
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from apps.taskq import api as taskq

from .models import Source

logger = logging.getLogger(__name__)

# Government / supranational domain suffixes we treat as official even when no
# source lives on that exact host yet. Deliberately conservative.
OFFICIAL_SUFFIXES = (
    ".gov",
    ".gov.uk",
    ".gc.ca",
    ".canada.ca",
    ".europa.eu",
    ".bund.de",
    ".go.jp",
    ".govt.nz",
    ".gov.au",
    ".gov.ie",
)

# A link is worth following only if its URL or anchor text mentions one of these.
KEYWORDS = (
    "visa",
    "residence",
    "permit",
    "immigration",
    "family",
    "reunif",
    "spouse",
    "partner",
    "depend",
    "children",
    "recognition",
    "qualification",
    "diploma",
    "degree",
    "work",
    "employ",
    "job",
    "skilled",
    "worker",
    "blue card",
    "blue-card",
    "opportunity card",
    "opportunity-card",
    "ausbildung",
    "vocational",
    "training",
    "student",
    "study",
    "graduate",
    "language",
    "german",
    "settlement",
    "permanent",
    "citizen",
    "salary",
    "requirements",
    "eligib",
    "apply",
    "application",
)

# Links that look relevant by keyword but are never substantive content.
EXCLUDE = (
    "/print",
    "/login",
    "/signin",
    "/register",
    "/search",
    "/sitemap",
    "/cookie",
    "/privacy",
    "/datenschutz",
    "/impressum",
    "/contact",
    "/kontakt",
    "/press",
    "/presse",
    "/newsletter",
    "/accessibility",
    "/terms",
    "/feedback",
    "/share",
    "facebook.",
    "twitter.",
    "x.com/",
    "linkedin.",
    "youtube.",
    "youtu.be",
    "instagram.",
    "wa.me/",
    ".pdf",
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".zip",
    ".doc",
    ".xls",
)

# Anchor text too generic to name a source by; fall back to the URL slug.
_GENERIC_ANCHORS = {
    "",
    "here",
    "more",
    "read more",
    "learn more",
    "find out more",
    "click here",
    "link",
    "this page",
    "website",
    "home",
    "back",
    "next",
    "continue",
}

# At most this many new pages per guide per run: a hub adds a handful, not a flood.
MAX_PER_GUIDE = 8


def _host(url: str) -> str:
    return urlsplit(url).netloc.lower()


def allowed_hosts() -> set[str]:
    """Hosts we already trust: every active source lives on one."""
    return {_host(url) for url in Source.objects.filter(is_active=True).values_list("url", flat=True) if url}


def is_official(host: str, allowed: set[str]) -> bool:
    host = host.lower()
    return host in allowed or host.endswith(OFFICIAL_SUFFIXES)


def is_relevant(url: str, anchor: str) -> bool:
    hay = f"{url} {anchor}".lower()
    return any(keyword in hay for keyword in KEYWORDS)


def _name_from(url: str, anchor: str) -> str:
    """A readable source name: the anchor text, or the URL slug when it is generic."""
    anchor = (anchor or "").strip()
    if anchor.lower() not in _GENERIC_ANCHORS:
        return anchor[:200]
    slug = urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]
    slug = slug.split(".")[0].replace("-", " ").replace("_", " ").strip()
    return (slug.title() or url)[:200]


def candidates(links: list[tuple[str, str]], guide_url: str, allowed: set[str]) -> list[tuple[str, str]]:
    """The official, on-topic links from a guide, minus the guide's own URL and
    boilerplate, deduped and in page order."""
    guide_host = _host(guide_url)
    trusted = allowed | {guide_host}
    seen: set[str] = set()
    out: list[tuple[str, str]] = []
    for url, anchor in links:
        if url == guide_url or url in seen:
            continue
        low = url.lower()
        if any(bad in low for bad in EXCLUDE):
            continue
        if not is_official(_host(url), trusted):
            continue
        if not is_relevant(url, anchor):
            continue
        seen.add(url)
        out.append((url, anchor))
    return out


def absorb(route, guide: Source, links: list[tuple[str, str]]) -> dict:
    """Add the guide's official, on-topic detail pages to ``route`` as reference
    sources. Fully automatic: new pages are created and queued for a fetch, and
    linked to the route. Idempotent — a page already linked is left alone.

    Returns ``{"created": n, "linked": n, "considered": n}``.
    """
    picks = candidates(links, guide.url, allowed_hosts())[:MAX_PER_GUIDE]
    created = 0
    linked = 0
    for url, anchor in picks:
        source, was_created = Source.objects.get_or_create(
            url=url,
            defaults={
                "name": _name_from(url, anchor),
                "country": route.country,
                "publisher": guide.publisher,
                "kind": Source.Kind.OFFICIAL_PAGE,
            },
        )
        if was_created:
            created += 1
            # Queue the first fetch now; the change-watch keeps it fresh after.
            taskq.enqueue(
                "sources.check",
                {"source_id": str(source.pk)},
                singleflight_key=f"sources.check:{source.pk}",
                subject=f"source:{source.pk}",
            )
        if not route.reference_sources.filter(pk=source.pk).exists():
            route.reference_sources.add(source)
            linked += 1
    if created or linked:
        logger.info(
            "Discovery for %s via %s: %d new sources, %d newly linked (of %d considered)",
            route.code,
            guide.url,
            created,
            linked,
            len(picks),
        )
    return {"created": created, "linked": linked, "considered": len(picks)}
