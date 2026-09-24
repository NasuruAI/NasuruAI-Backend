"""Import an official correspondence table between two occupation systems.

    python manage.py import_crosswalk --from isco08 --to soc2020 --file map.csv \\
        --from-column "ISCO-08" --to-column "SOC 2020"
"""

import csv

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.candidates.models import OccupationCode, OccupationCrosswalk


class Command(BaseCommand):
    help = "Import an occupation crosswalk from CSV."

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="from_system", required=True, choices=OccupationCode.System.values)
        parser.add_argument("--to", dest="to_system", required=True, choices=OccupationCode.System.values)
        parser.add_argument("--file", required=True)
        parser.add_argument("--from-column", default="from")
        parser.add_argument("--to-column", default="to")
        parser.add_argument("--encoding", default="utf-8-sig")

    def handle(self, *args, from_system, to_system, file, from_column, to_column, encoding, **options):
        if from_system == to_system:
            raise CommandError("A crosswalk joins two different systems.")
        try:
            with open(file, newline="", encoding=encoding) as handle:
                rows = list(csv.DictReader(handle))
        except OSError as exc:
            raise CommandError(str(exc)) from exc

        pairs = {((row.get(from_column) or "").strip(), (row.get(to_column) or "").strip()) for row in rows}
        pairs = {pair for pair in pairs if all(pair)}
        with transaction.atomic():
            OccupationCrosswalk.objects.bulk_create(
                [
                    OccupationCrosswalk(from_system=from_system, from_code=a, to_system=to_system, to_code=b)
                    for a, b in pairs
                ],
                ignore_conflicts=True,
            )
        self.stdout.write(self.style.SUCCESS(f"{from_system}→{to_system}: {len(pairs)} pairs imported."))
