"""Seed researched relocation costs for the German routes, so the plan's
"What it costs" stops saying "not priced yet".

**Seeded stale on purpose, like the starter ruleset (see ``seed_rules``).**
The figures below come from a web sweep of official portals (Make it in
Germany, the ZAB, Goethe-Institut Nigeria) and — for the volatile lines (the
flight, the euro rate) — commercial snapshots, checked December 2026. They are
*not* a researcher reading each official fee page on the day. So every row is
seeded with a verification date in the distant past: it shows its figure, but
carries an "awaiting re-check" provenance and counts as stale until a researcher
verifies the source through the staff workflow.

A guessed fee is worse than a missing one, so anything we could not source
(document translation and apostille, the employee health-insurance share) is
left out rather than invented — the pathway total is reported as a floor.

Idempotent: re-running updates the seeded rows by (route, category, label).

    uv run python manage.py seed_route_costs
"""

from datetime import UTC, date, datetime
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.pathways.models import RouteCost
from apps.rules.models import Route
from apps.sources.models import FxRate, Source

# Stale from the start: these are secondary-source figures, not a verified read.
UNVERIFIED = datetime(2000, 1, 1, tzinfo=UTC)
Cat = RouteCost.Category
Per = RouteCost.Per
K = Source.Kind

# Sources the costs cite. Keyed by URL; the official German ones are already
# created by seed_sources, the rest are created here.
SOURCES = {
    "miig_blue": (
        "EU Blue Card (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/eu-blue-card",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    "miig_oc": (
        "Opportunity Card (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/job-search-opportunity-card",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    "miig_ausbildung": (
        "Vocational training / Ausbildung (Make it in Germany)",
        "https://www.make-it-in-germany.com/en/visa-residence/types/vocational-training",
        "Federal Government of Germany",
        K.OFFICIAL_PAGE,
    ),
    "zab": (
        "ZAB Statement of Comparability (fees)",
        "https://www.kmk.org/zab/central-office-for-foreign-education/statement-of-comparability-for-foreign-higher-education-qualifications.html",
        "ZAB (Central Office for Foreign Education)",
        K.OFFICIAL_PAGE,
    ),
    "goethe_ng": (
        "Goethe-Institut Nigeria exam fees",
        "https://www.goethe.de/ins/ng/en/spr/prf/anm.html",
        "Goethe-Institut Nigeria",
        K.INSTITUTION_SITE,
    ),
    "flight": (
        "Lagos–Frankfurt fares (Skyscanner)",
        "https://www.skyscanner.ie/routes/los/fran/lagos-to-frankfurt.html",
        "Skyscanner (fare aggregator)",
        K.MANUAL,
    ),
    "fx": (
        "EUR/NGN rate (XE)",
        "https://www.xe.com/currencycharts/?from=EUR&to=NGN",
        "XE.com",
        K.MANUAL,
    ),
}

# (route_code, source_key, category, label, amount, currency, per, quantity, optional)
COSTS = [
    # Opportunity Card (Chancenkarte): the job-seeker entry route. You prove you
    # can support yourself (blocked account) rather than through a salary.
    (
        "de-opportunity-card",
        "miig_oc",
        Cat.VISA_FEE,
        "National (D) visa fee",
        "75",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-opportunity-card",
        "miig_oc",
        Cat.PROOF_OF_FUNDS,
        "Proof of funds (blocked account)",
        "1091",
        "EUR",
        Per.MONTH,
        12,
        False,
    ),
    (
        "de-opportunity-card",
        "zab",
        Cat.CREDENTIALS,
        "Degree recognition (ZAB Statement of Comparability)",
        "208",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-opportunity-card",
        "flight",
        Cat.TRAVEL,
        "Flight to Germany (one way)",
        "372",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-opportunity-card",
        "goethe_ng",
        Cat.TEST,
        "German language test (Goethe B1)",
        "146000",
        "NGN",
        Per.ONCE,
        1,
        True,  # points help, not required: left out of the headline total
    ),
    # EU Blue Card: a job offer at the salary threshold proves your means, so
    # there is no blocked account. Entered directly, you still pay the visa, the
    # residence permit, recognition and the flight.
    ("de-blue-card", "miig_blue", Cat.VISA_FEE, "National (D) visa fee", "75", "EUR", Per.ONCE, 1, False),
    (
        "de-blue-card",
        "miig_blue",
        Cat.VISA_FEE,
        "Residence permit (electronic eAT)",
        "100",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-blue-card",
        "zab",
        Cat.CREDENTIALS,
        "Degree recognition (ZAB Statement of Comparability)",
        "208",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    ("de-blue-card", "flight", Cat.TRAVEL, "Flight to Germany (one way)", "372", "EUR", Per.ONCE, 1, False),
    # Vocational training (Ausbildung): paid training, so no blocked account — the
    # training salary (nursing ~€1,340/mo) covers the funds requirement. The real
    # cost is reaching B2 German before you start.
    (
        "de-ausbildung",
        "miig_ausbildung",
        Cat.VISA_FEE,
        "National (D) visa fee",
        "75",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-ausbildung",
        "goethe_ng",
        Cat.TEST,
        "German course to B2 (Goethe, A1–B2)",
        "600000",
        "NGN",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-ausbildung",
        "goethe_ng",
        Cat.TEST,
        "German exam (Goethe-Zertifikat B2)",
        "160000",
        "NGN",
        Per.ONCE,
        1,
        False,
    ),
    (
        "de-ausbildung",
        "flight",
        Cat.TRAVEL,
        "Flight to Germany (one way)",
        "372",
        "EUR",
        Per.ONCE,
        1,
        False,
    ),
]

# One euro in naira. A card rate (what a naira card is actually charged), a few
# per cent above the ~₦1,590 mid-market of late 2026; volatile, so stale too.
EUR_NGN = Decimal("1650")


class Command(BaseCommand):
    help = "Seed researched (stale) relocation costs for the German routes."

    def handle(self, *args, **options):
        sources: dict[str, Source] = {}
        for key, (name, url, publisher, kind) in SOURCES.items():
            sources[key], _ = Source.objects.update_or_create(
                url=url, defaults={"name": name, "country": "DE", "publisher": publisher, "kind": kind}
            )

        with transaction.atomic():
            FxRate.objects.update_or_create(
                base="EUR",
                quote="NGN",
                kind=FxRate.Kind.CARD,
                as_of=date(2026, 12, 9),
                defaults={
                    "rate": EUR_NGN,
                    "source": sources["fx"],
                    "verified_at": UNVERIFIED,
                    "recheck_after": UNVERIFIED,
                },
            )

            created = updated = skipped = 0
            for code, src, category, label, amount, currency, per, quantity, optional in COSTS:
                route = Route.objects.filter(code=code).first()
                if route is None:
                    self.stderr.write(f"Route {code} not found — run seed_rules first. Skipping {label}.")
                    skipped += 1
                    continue
                _, was_created = RouteCost.objects.update_or_create(
                    route=route,
                    category=category,
                    label=label,
                    defaults={
                        "amount": Decimal(amount),
                        "currency": currency,
                        "per": per,
                        "quantity": quantity,
                        "optional": optional,
                        "source": sources[src],
                        "verified_at": UNVERIFIED,
                        "recheck_after": UNVERIFIED,
                    },
                )
                created += was_created
                updated += not was_created

        self.stdout.write(
            self.style.SUCCESS(
                f"Route costs: {created} created, {updated} updated, {skipped} skipped. "
                "Seeded stale — verify each source through the staff workflow to clear the flag."
            )
        )
