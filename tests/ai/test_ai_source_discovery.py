"""apps.sources.discovery — following a route guide out to its official pages.

Discovery keeps each route's grounded-Q&A corpus current with no curation: once
a day it reads a guide's links and adds the official, on-topic detail pages to
``route.reference_sources``. These tests pin the two guardrails (official host,
on-topic link) and the fully-automatic absorb (create, link, queue a fetch).
"""

import pytest

from apps.rules.models import Route
from apps.sources import discovery, fetch, normalize
from apps.sources.models import Source
from apps.taskq import api as taskq
from apps.taskq.models import TaskRun
from apps.taskq.worker import execute

pytestmark = pytest.mark.django_db

GUIDE_URL = "https://www.gov.uk/skilled-worker-visa"


def guide_html() -> str:
    return """<html><body><main>
    <h1>Skilled Worker visa</h1>
    <p>Read about <a href="/skilled-worker-visa/your-partner-and-children">your partner
       and children</a> and how to <a href="https://www.gov.uk/skilled-worker-visa/apply">apply</a>.</p>
    <p>See the <a href="https://home-affairs.ec.europa.eu/family-reunification_en">EU family
       reunification</a> rules.</p>
    <p>Background on <a href="https://en.wikipedia.org/wiki/Travel_visa">visas</a>,
       our <a href="/help/cookies">cookies</a>, and
       <a href="https://twitter.com/ukhomeoffice">follow us</a>.</p>
    <p><a href="mailto:x@gov.uk">Email</a> · <a href="#top">Back to top</a> ·
       <a href="https://www.gov.uk/skilled-worker-visa">this page</a></p>
    </main></body></html>"""


@pytest.fixture
def guide(db):
    return Source.objects.create(
        name="UK Skilled Worker visa", url=GUIDE_URL, country="GB", publisher="Home Office"
    )


@pytest.fixture
def route(guide):
    return Route.objects.create(
        code="gb-skilled-worker",
        country="GB",
        name="Skilled Worker visa",
        family=Route.Family.WORK,
        guide_source=guide,
    )


# --- Link extraction -----------------------------------------------------------


def test_extract_links_resolves_relatives_dedups_and_drops_non_links():
    html = """<a href="/a/b">A</a> <a href="https://x.test/c#frag">C</a>
    <a href="/a/b">A again</a> <a href="#top">top</a>
    <a href="mailto:x@y.z">mail</a> <a href="https://x.test/c">C bare</a>"""
    links = normalize.extract_links(html, "https://x.test/start")
    urls = [u for u, _ in links]
    # Relative resolved, fragment dropped, self-#/mailto gone, /c deduped once.
    assert urls == ["https://x.test/a/b", "https://x.test/c"]
    assert dict(links)["https://x.test/a/b"] == "A"


def test_fetch_populates_links_for_html(web, guide):
    web[GUIDE_URL] = (200, guide_html())
    fetched = fetch.fetch(GUIDE_URL)
    urls = {u for u, _ in fetched.links}
    assert "https://www.gov.uk/skilled-worker-visa/your-partner-and-children" in urls
    assert "https://en.wikipedia.org/wiki/Travel_visa" in urls  # extracted; filtered later


# --- The two guardrails --------------------------------------------------------


def test_candidates_keep_only_official_on_topic_links(guide):
    links = normalize.extract_links(guide_html(), GUIDE_URL)
    picks = {u for u, _ in discovery.candidates(links, GUIDE_URL, discovery.allowed_hosts())}
    # Kept: a gov.uk detail page, and an EU page (europa.eu suffix) — both on-topic.
    assert "https://www.gov.uk/skilled-worker-visa/your-partner-and-children" in picks
    assert "https://home-affairs.ec.europa.eu/family-reunification_en" in picks
    assert "https://www.gov.uk/skilled-worker-visa/apply" in picks
    # Dropped: off-domain (wikipedia, twitter), boilerplate (/cookies), the guide itself.
    assert "https://en.wikipedia.org/wiki/Travel_visa" not in picks
    assert "https://twitter.com/ukhomeoffice" not in picks
    assert "https://www.gov.uk/help/cookies" not in picks
    assert GUIDE_URL not in picks


def test_an_official_host_with_an_off_topic_link_is_dropped(guide):
    links = [("https://www.gov.uk/government/history", "our history")]
    assert discovery.candidates(links, GUIDE_URL, discovery.allowed_hosts()) == []


# --- Absorb: create, link, queue, idempotent -----------------------------------


def test_absorb_creates_sources_links_them_and_queues_a_fetch(route, guide):
    links = normalize.extract_links(guide_html(), GUIDE_URL)
    result = discovery.absorb(route, guide, links)

    assert result["linked"] == 3 and result["created"] == 3
    linked = set(route.reference_sources.values_list("url", flat=True))
    assert "https://www.gov.uk/skilled-worker-visa/your-partner-and-children" in linked
    assert "https://home-affairs.ec.europa.eu/family-reunification_en" in linked
    # Each new page inherits the route's country and the guide's publisher, and
    # is queued for the change-watch to fetch.
    partner = Source.objects.get(url="https://www.gov.uk/skilled-worker-visa/your-partner-and-children")
    assert partner.country == "GB" and partner.publisher == "Home Office"
    assert TaskRun.objects.filter(kind="sources.check").count() == 3


def test_absorb_is_idempotent(route, guide):
    links = normalize.extract_links(guide_html(), GUIDE_URL)
    discovery.absorb(route, guide, links)
    again = discovery.absorb(route, guide, links)
    assert again == {"created": 0, "linked": 0, "considered": 3}
    assert route.reference_sources.count() == 3


def test_absorb_links_an_existing_source_without_recreating_it(route, guide):
    existing = Source.objects.create(
        name="Partner and children",
        url="https://www.gov.uk/skilled-worker-visa/your-partner-and-children",
        country="GB",
    )
    result = discovery.absorb(route, guide, normalize.extract_links(guide_html(), GUIDE_URL))
    # The pre-existing page is linked but not created again (2 new, 3 linked).
    assert result["created"] == 2 and result["linked"] == 3
    assert route.reference_sources.filter(pk=existing.pk).exists()


def test_absorb_caps_how_many_a_single_guide_adds(route, guide, monkeypatch):
    monkeypatch.setattr(discovery, "MAX_PER_GUIDE", 2)
    result = discovery.absorb(route, guide, normalize.extract_links(guide_html(), GUIDE_URL))
    assert result["linked"] == 2
    assert route.reference_sources.count() == 2


# --- The task, end to end ------------------------------------------------------


def run_discover(route) -> dict:
    enqueued = taskq.enqueue("sources.discover", {"route_id": str(route.pk)})
    execute(enqueued.id)
    return TaskRun.objects.get(pk=enqueued.id).result or {}


def test_the_discover_task_grows_the_corpus_from_the_live_guide(web, route):
    web[GUIDE_URL] = (200, guide_html())
    result = run_discover(route)
    assert result["outcome"] == "ok" and result["linked"] == 3
    assert route.reference_sources.filter(
        url="https://home-affairs.ec.europa.eu/family-reunification_en"
    ).exists()


def test_the_discover_task_reports_a_route_without_a_guide(db):
    bare = Route.objects.create(code="xx-no-guide", country="XX", name="No guide", family=Route.Family.WORK)
    assert run_discover(bare)["outcome"] == "no_guide"
