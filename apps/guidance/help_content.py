"""What the help assistant may read about Nasuru itself.

Two kinds of page, both quoted word for word like the official ones:

* **Help topics** (:class:`HelpTopic`) are staff-editable. ``DEFAULT_TOPICS``
  seeds them once (by migration); after that the admin owns the wording.
* **Live pages** are built from current data when a question is answered, so
  they can't drift: support contacts, plans and prices, the agency disclosure,
  and where each feature lives in the app.

Every sentence here must be true of the product. Prices are never written down:
they come from the active plans.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from django.conf import settings

DEFAULT_TOPICS = [
    {
        "slug": "what-nasuru-does",
        "title": "What Nasuru AI does",
        "link": "/ai/how-it-works",
        "body": (
            "Nasuru AI helps people plan a move abroad to study or work. "
            "You start by answering a few questions about your schooling, work and goals; no documents are needed to start. "
            "Nasuru shows only the visa routes you qualify for, each checked against the live rules. "
            "It shows employers who can actually sponsor you. "
            "It drafts forms, letters and a tailored CV from your own facts. "
            "You review and submit your applications yourself; Nasuru never submits them for you. "
            "Nasuru never guarantees a visa and never charges for a job."
        ),
    },
    {
        "slug": "where-answers-come-from",
        "title": "Where Nasuru's information comes from",
        "link": "/ai/trust",
        "body": (
            "Every immigration rule in Nasuru is tracked against its official government source. "
            "Each rule is dated and reviewed when its official page changes. "
            "Every figure Nasuru shows carries its source, so you can check it. "
            "Nasuru's information is not legal advice."
        ),
    },
    {
        "slug": "your-data",
        "title": "Your data and privacy",
        "link": "/ai/settings/data",
        "body": (
            "You can export or delete your data from Your data in settings, at /ai/settings/data. "
            'Data protection requests go to support@nasuru.com with the subject line "Data protection request". '
            "Nasuru responds to data protection requests within 30 days."
        ),
    },
    {
        "slug": "job-scams",
        "title": "Job and visa scams",
        "link": "/ai/check-offer",
        "body": (
            "A genuine employer never charges you for a job or a visa sponsorship. "
            "You can check a job offer for scam signs with Check offer, at /ai/check-offer."
        ),
    },
]

#: Where each feature lives, as the app's own navigation names it.
APP_MAP = [
    ("Plan", "/ai/plan", "your plan and next steps"),
    ("Journey", "/ai/journey", "your progress, levels and badges"),
    ("Pathways", "/ai/plan/pathways", "the pathways from where you are to where you want to be"),
    ("Routes", "/ai/routes", "the visa routes and whether you qualify"),
    ("Compare destinations", "/ai/compare", "countries side by side"),
    ("Visa guide", "/ai/visa", "the steps and checklist for a visa route"),
    ("Jobs", "/ai/jobs", "jobs with employers who can sponsor a visa"),
    ("Ausbildung", "/ai/jobs/ausbildung", "paid vocational training places in Germany"),
    ("Job alerts", "/ai/jobs/alerts", "alerts for new jobs"),
    ("Saved jobs", "/ai/jobs/saved", "the jobs you saved"),
    ("Check offer", "/ai/check-offer", "checking a job offer for scam signs"),
    ("Interview practice", "/ai/interview", "practising for interviews"),
    ("Referrals", "/ai/referrals", "inviting friends"),
    ("Study", "/ai/study", "programmes you can get into, ranked by total cost"),
    ("Scholarships", "/ai/study/scholarships", "scholarships you could hold"),
    ("Credentials", "/ai/credentials", "getting your transcripts and certificates"),
    ("My application", "/ai/my-application", "your application"),
    ("Track", "/ai/track", "your application board"),
    ("Deadlines", "/ai/deadlines", "your deadlines"),
    ("Rule changes", "/ai/changes/mine", "rule changes that affect you"),
    ("Documents", "/ai/documents", "your document vault"),
    ("Answer packs", "/ai/packs", "prepared answers for application forms"),
    ("CV Studio", "/ai/cv", "a tailored CV"),
    ("Funds checker", "/ai/funds", "checking the money you must show"),
    ("Fees", "/ai/fees", "fees for foreign portals, in naira"),
    ("Arrival", "/ai/arrival", "your first weeks after you arrive"),
    ("Profile", "/ai/profile", "your profile"),
    ("Subscription", "/ai/billing", "your plan and payments"),
    ("Notifications", "/ai/settings/notifications", "how Nasuru contacts you"),
    ("Extension", "/ai/settings/extension", "the browser extension that fills application forms"),
    ("Your data", "/ai/settings/data", "exporting or deleting your data"),
]


@dataclass(frozen=True)
class HelpPage:
    """A Nasuru help page, shaped like a watched :class:`Source` for answering."""

    pk: str
    name: str
    url: str
    normalized_text: str
    status: str = "ok"


def seed_topics(model: Any) -> None:
    """Create any missing default topic; never touch one the admin has edited.
    Takes the model so the data migration can pass its historical one."""
    for order, topic in enumerate(DEFAULT_TOPICS):
        model.objects.get_or_create(slug=topic["slug"], defaults={**topic, "display_order": order * 10})


def support_page() -> HelpPage:
    number = settings.SUPPORT_WHATSAPP_NUMBER
    return HelpPage(
        pk="help:support",
        name="Contact Nasuru support",
        url="/ai/help",
        normalized_text=(
            f"You can chat with a person on Nasuru's support team on WhatsApp at {number}. "
            f"The same number takes calls. "
            f"Nasuru's support email is {settings.SUPPORT_EMAIL}. "
            f"Support hours are {settings.SUPPORT_HOURS}."
        ),
    )


def app_map_page() -> HelpPage:
    lines = [f"{label} is at {href}: {what}." for label, href, what in APP_MAP]
    return HelpPage(
        pk="help:app-map",
        name="Where things are in Nasuru",
        url="/ai/plan",
        normalized_text=" ".join(lines),
    )


def agency_page() -> HelpPage:
    from apps.catalogue.handoff import DISCLOSURE

    return HelpPage(pk="help:agency", name="Nasuru Agency", url="/ai/study", normalized_text=DISCLOSURE)


def plans_page() -> HelpPage | None:
    from apps.billing.models import Plan

    def naira(amount) -> str:
        return f"₦{amount:,.0f}"

    lines = []
    for plan in Plan.objects.filter(is_active=True).order_by("display_order"):
        if plan.period == Plan.Period.FREE:
            line = f"The {plan.name} plan is free."
        elif plan.weekly_price is not None:
            prices = [f"{naira(plan.weekly_price)} a week"]
            if plan.monthly_price is not None:
                prices.append(f"{naira(plan.monthly_price)} a month")
            if plan.yearly_price is not None:
                prices.append(f"{naira(plan.yearly_price)} a year")
            line = f"The {plan.name} plan costs " + ", or ".join(prices) + "."
        else:
            continue
        if plan.tagline:
            line += f" {plan.tagline.rstrip('.')}."
        lines.append(line)
    if not lines:
        return None
    lines.append("You can see and change your plan on the Subscription page, at /ai/billing.")
    return HelpPage(
        pk="help:plans", name="Nasuru plans and prices", url="/ai/pricing", normalized_text=" ".join(lines)
    )


def topic_pages() -> list[HelpPage]:
    from .models import HelpTopic

    return [
        HelpPage(
            pk=f"help:{topic.slug}",
            name=topic.title,
            url=topic.link or "/ai/help",
            normalized_text=topic.body,
        )
        for topic in HelpTopic.objects.filter(is_active=True)
    ]


def help_pages() -> list[HelpPage]:
    pages = [support_page(), *topic_pages(), app_map_page(), agency_page()]
    plans = plans_page()
    return [*pages, plans] if plans else pages
