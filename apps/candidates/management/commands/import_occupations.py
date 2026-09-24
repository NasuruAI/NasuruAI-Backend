"""Import an official occupation classification from its publisher's CSV.

    python manage.py import_occupations --system noc2021 --file noc.csv \\
        --code-column "Code - NOC 2021 V1.0" --title-column "Class title" --source-url <page>

Codes are never typed by hand: wrong codes would send candidates to the wrong
salary thresholds. Re-running updates titles; codes missing from the new file
are reported, not deleted, so a researcher can check them.
"""

import csv

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.candidates.models import OccupationCode
from apps.sources.models import Source


class Command(BaseCommand):
    help = "Import an occupation classification (ISCO-08, SOC 2020, NOC 2021, KldB 2010, O*NET) from CSV."

    def add_arguments(self, parser):
        parser.add_argument("--system", required=True, choices=OccupationCode.System.values)
        parser.add_argument("--file", required=True)
        parser.add_argument("--code-column", default="code")
        parser.add_argument("--title-column", default="title")
        parser.add_argument("--teer-column", default="", help="NOC only.")
        parser.add_argument("--source-url", default="", help="The official page the file came from.")
        parser.add_argument("--encoding", default="utf-8-sig")

    def handle(
        self, *args, system, file, code_column, title_column, teer_column, source_url, encoding, **options
    ):
        source = Source.objects.filter(url=source_url).first() if source_url else None
        if source_url and source is None:
            raise CommandError(f"Register the source first (seed_sources or the staff API): {source_url}")
        try:
            with open(file, newline="", encoding=encoding) as handle:
                rows = list(csv.DictReader(handle))
        except OSError as exc:
            raise CommandError(str(exc)) from exc
        if rows and (code_column not in rows[0] or title_column not in rows[0]):
            raise CommandError(f"Columns found: {', '.join(rows[0])}")

        seen, created, updated = set(), 0, 0
        with transaction.atomic():
            for row in rows:
                code = (row.get(code_column) or "").strip()
                title = (row.get(title_column) or "").strip()
                if not code or not title:
                    continue
                teer = None
                if teer_column and (row.get(teer_column) or "").strip().isdigit():
                    teer = int(row[teer_column])
                _, was_created = OccupationCode.objects.update_or_create(
                    system=system, code=code, defaults={"title": title[:300], "teer": teer, "source": source}
                )
                seen.add(code)
                created += was_created
                updated += not was_created
        missing = OccupationCode.objects.filter(system=system).exclude(code__in=seen).count()
        self.stdout.write(self.style.SUCCESS(f"{system}: {created} created, {updated} updated."))
        if missing:
            self.stdout.write(
                self.style.WARNING(f"{missing} existing codes are not in this file; review them.")
            )
