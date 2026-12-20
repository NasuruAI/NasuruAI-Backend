"""Bring the agency's programme catalogue into study search.

    python manage.py sync_school_catalogue            # every destination
    python manage.py sync_school_catalogue --country DE

Safe to run again: rows are matched to the ones synced before. See
``apps.catalogue.bridge`` for what is copied and how.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.candidates.models import DESTINATIONS
from apps.catalogue import bridge


class Command(BaseCommand):
    help = "Copy the agency's schools and programmes into the study catalogue."

    def add_arguments(self, parser):
        parser.add_argument("--country", action="append", help="Destination ISO code; repeatable.")

    def handle(self, *args, **options):
        countries = [c.upper() for c in options["country"] or DESTINATIONS]
        unknown = [c for c in countries if c not in DESTINATIONS]
        if unknown:
            raise CommandError(f"Not a destination: {', '.join(unknown)}.")
        result = bridge.sync(countries)
        self.stdout.write(
            self.style.SUCCESS(
                f"{result.created} programmes added, {result.updated} updated, "
                f"{result.deactivated} deactivated; {result.institutions} institutions and "
                f"{result.intakes} intakes added."
            )
        )
        for reason, count in sorted(result.skipped.items()):
            self.stdout.write(f"Skipped {count}: {reason}.")
