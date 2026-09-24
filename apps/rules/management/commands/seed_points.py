"""Seed the points tables, unverified (see apps/rules/points_tables.py).

Like seed_rules: every table is stale until a researcher compares it with its
official source and verifies that source.
"""

from datetime import UTC, date, datetime

from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.rules import points_tables as t
from apps.rules.models import PointsScheme
from apps.sources.models import Source

UNVERIFIED = datetime(2000, 1, 1, tzinfo=UTC)

SCHEMES = [
    (PointsScheme.Scheme.CA_CRS, t.CA_CRS, t.CA_CRS_SOURCE),
    (PointsScheme.Scheme.DE_OPPORTUNITY_CARD, t.DE_OPPORTUNITY_CARD, t.DE_OPPORTUNITY_CARD_SOURCE),
    (PointsScheme.Scheme.GB_SKILLED_WORKER, t.GB_SKILLED_WORKER, t.GB_SKILLED_WORKER_SOURCE),
]


class Command(BaseCommand):
    help = "Seed the CRS, Opportunity Card and UK points tables (unverified)."

    def handle(self, *args, **options):
        call_command("seed_sources", verbosity=0)
        with transaction.atomic():
            for scheme, table, url in SCHEMES:
                PointsScheme.objects.update_or_create(
                    scheme=scheme,
                    effective_from=date(2025, 1, 1),
                    defaults={
                        "table": table,
                        "source": Source.objects.get(url=url),
                        "verified_at": UNVERIFIED,
                        "recheck_after": UNVERIFIED,
                    },
                )
        self.stdout.write(
            self.style.WARNING(
                f"Seeded {len(SCHEMES)} points tables — UNVERIFIED until a researcher checks them."
            )
        )
