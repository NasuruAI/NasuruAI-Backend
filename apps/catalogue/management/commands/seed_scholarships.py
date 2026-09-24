"""Seed the major scholarships for African students (M4-5), UNVERIFIED.

Names, providers, where they can be used and official pages only. Values,
deadlines and award counts change every year, so they are left blank for a
researcher to fill from the provider's page; every row starts stale (verified
in 2000) and shows as awaiting verification. Rows a researcher has already
edited are never overwritten.
"""

from datetime import UTC, datetime

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.catalogue.models import Scholarship
from apps.sources.models import Source

UNVERIFIED = datetime(2000, 1, 1, tzinfo=UTC)
AFRICA = ["NG", "GH", "KE"]

#: (name, provider, url, countries, levels, nationalities, return_home_required, return_home_note)
SCHOLARSHIPS = [
    (
        "Chevening Scholarships",
        "UK Foreign, Commonwealth & Development Office",
        "https://www.chevening.org/",
        ["GB"],
        ["master"],
        AFRICA,
        True,
        "Scholars must return to their country of citizenship for at least two years.",
    ),
    (
        "Commonwealth Master's Scholarships",
        "Commonwealth Scholarship Commission in the UK",
        "https://cscuk.fcdo.gov.uk/",
        ["GB"],
        ["master"],
        AFRICA,
        None,
        "",
    ),
    (
        "DAAD Development-Related Postgraduate Courses (EPOS)",
        "DAAD",
        "https://www.daad.de/en/",
        ["DE"],
        ["master", "doctorate"],
        AFRICA,
        None,
        "",
    ),
    (
        "Erasmus Mundus Joint Masters",
        "European Commission",
        "https://erasmus-plus.ec.europa.eu/",
        ["DE", "NL", "IE"],
        ["master"],
        ["*"],
        None,
        "",
    ),
    (
        "Mastercard Foundation Scholars Program",
        "Mastercard Foundation",
        "https://mastercardfdn.org/",
        ["CA", "US"],
        ["bachelor", "master"],
        AFRICA,
        None,
        "",
    ),
    (
        "Swiss Government Excellence Scholarships",
        "Swiss Confederation (FCS)",
        "https://www.sbfi.admin.ch/",
        ["CH"],
        ["doctorate"],
        AFRICA,
        None,
        "",
    ),
    (
        "Government of Ireland International Education Scholarships",
        "Higher Education Authority (Ireland)",
        "https://hea.ie/",
        ["IE"],
        ["bachelor", "master", "doctorate"],
        ["*"],
        None,
        "",
    ),
    (
        "Holland Scholarship",
        "Dutch Ministry of Education and Dutch universities",
        "https://www.studyinnl.org/",
        ["NL"],
        ["bachelor", "master"],
        ["*"],
        None,
        "",
    ),
    (
        "Fulbright Foreign Student Program",
        "US Department of State",
        "https://foreign.fulbrightonline.org/",
        ["US"],
        ["master", "doctorate"],
        AFRICA,
        True,
        "Usually a J-1 visa with a two-year home-country residence requirement.",
    ),
]


class Command(BaseCommand):
    help = "Seed the major scholarships (unverified: stale until a researcher verifies them)."

    @transaction.atomic
    def handle(self, *args, **options):
        created = 0
        for name, provider, url, countries, levels, nationalities, home, note in SCHOLARSHIPS:
            source, _ = Source.objects.get_or_create(
                url=url,
                defaults={"name": provider, "publisher": provider, "kind": Source.Kind.OFFICIAL_PAGE},
            )
            _, made = Scholarship.objects.get_or_create(
                name=name,
                provider=provider,
                defaults={
                    "countries": countries,
                    "levels": levels,
                    "nationalities": nationalities,
                    "url": url,
                    "return_home_required": home,
                    "return_home_note": note,
                    "source": source,
                    "verified_at": UNVERIFIED,
                    "recheck_after": UNVERIFIED,
                },
            )
            created += made
        self.stdout.write(
            self.style.SUCCESS(
                f"{created} scholarships seeded ({len(SCHOLARSHIPS) - created} already present) — UNVERIFIED until a "
                "researcher adds this year's value, deadline and award count from the provider's page."
            )
        )
