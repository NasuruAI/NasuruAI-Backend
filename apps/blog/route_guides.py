"""The route guides, as blog posts.

The guides were written as structured data (steps, documents, a costs table,
official sources). They live in ``content/route_guides.json`` and are turned
into ordinary Markdown posts here, so staff edit them in the blog like any
other article once they're seeded.

Every guide is held to one rule before it's written: its sources are official
government pages (or portals governments run), and nothing else.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from urllib.parse import urlparse

CONTENT = Path(__file__).parent / "content" / "route_guides.json"

#: Official government sites and the portals governments run. A guide citing
#: anything else is refused.
OFFICIAL_HOSTS = {
    "www.gov.uk",
    "www.gesetze-im-internet.de",
    "www.make-it-in-germany.com",
    "anabin.kmk.org",
    "www.anerkennung-in-deutschland.de",
    "digital.diplo.de",
    "www.federalregister.gov",
    "travel.state.gov",
    "studyinthestates.dhs.gov",
    "www.fmjfee.com",
    "ng.usembassy.gov",
    "www.uscis.gov",
    "www.canada.ca",
    "ircc.canada.ca",
    "www.quebec.ca",
    "www.arbeitsagentur.de",
    "www.ihk-lehrstellenboerse.de",
    "www.pflegeausbildung.net",
    "zab.kmk.org",
    "www.goethe.de",
    "nigeria.diplo.de",
    "ceac.state.gov",
    "flag.dol.gov",
    "www.jobbank.gc.ca",
    "secure.cic.gc.ca",
}

#: Country code → (category name, slug, description, order).
COUNTRIES = {
    "GB": ("United Kingdom", "united-kingdom", "Visa routes to the UK, from the official GOV.UK rules.", 10),
    "DE": ("Germany", "germany", "Ausbildung, the EU Blue Card and other routes to Germany.", 20),
    "CA": ("Canada", "canada", "Express Entry, provincial programs, study and work permits.", 30),
    "US": ("United States", "united-states", "Student and work visas for the United States.", 40),
}

ROUTE_GUIDE_TAG = "Route guide"
FEATURED_TAG = "Featured"


def load() -> list[dict]:
    return json.loads(CONTENT.read_text(encoding="utf-8"))


def unofficial_sources(guide: dict) -> list[str]:
    return [s["url"] for s in guide["sources"] if urlparse(s["url"]).hostname not in OFFICIAL_HOSTS]


def _cell(text: str) -> str:
    """Safe inside a Markdown table cell."""
    return " ".join(text.split()).replace("|", "\\|")


def _human_date(iso: str) -> str:
    day = date.fromisoformat(iso)
    return f"{day.day} {day:%B %Y}"


def published_at(guide: dict) -> datetime:
    return datetime.combine(date.fromisoformat(guide["published"]), datetime.min.time(), tzinfo=UTC)


def to_markdown(guide: dict) -> str:
    """The guide as one Markdown body, in the order the page used to show it.

    FAQs are not in the body: they become the post's FAQ entries, which the
    page renders and marks up as FAQPage.
    """
    out: list[str] = []
    if alert := guide.get("alert"):
        out.append(f"> **{alert['title']}**\n>\n> {alert['text']}")
    out.extend(guide["intro"])

    out.append("## At a glance")
    out.append("\n".join(f"- **{item['label']}:** {item['value']}" for item in guide["glance"]))

    out.append("## Step-by-step procedure")
    for number, step in enumerate(guide["steps"], start=1):
        out.append(f"### {number}. {step['title']}")
        out.append(step["text"])
        if step.get("points"):
            out.append("\n".join(f"- {point}" for point in step["points"]))

    out.append("## Documents you need")
    out.append("\n".join(f"- {doc}" for doc in guide["documents"]))

    out.append("## What it costs")
    rows = ["| Item | Amount |", "| --- | --- |"]
    for cost in guide["costs"]:
        item = cost["item"] + (f" ({cost['note']})" if cost.get("note") else "")
        rows.append(f"| {_cell(item)} | {_cell(cost['amount'])} |")
    out.append("\n".join(rows))
    if guide.get("costNote"):
        out.append(guide["costNote"])

    for section in guide["sections"]:
        out.append(f"## {section['heading']}")
        out.extend(section["paragraphs"])
        if section.get("points"):
            out.append("\n".join(f"- {point}" for point in section["points"]))

    out.append("## Official sources")
    out.append(
        "Every rule and figure above comes from these official government pages, checked on "
        f"{_human_date(guide['updated'])}. Rules change, so confirm the details there before you "
        "pay or apply."
    )
    out.append("\n".join(f"- [{s['name']}]({s['url']}) ({s['publisher']})" for s in guide["sources"]))
    return "\n\n".join(out) + "\n"
