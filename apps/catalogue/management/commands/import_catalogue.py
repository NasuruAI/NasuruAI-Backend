"""Import institutions or programmes from an official open-data CSV (M4-1).

    python manage.py import_catalogue --kind institutions --country CA --file dli.csv \\
        --source-url https://www.canada.ca/.../designated-learning-institutions-list.html
    python manage.py import_catalogue --kind programmes --file programmes.csv --source-url <publisher page>

Columns (header names; extra columns are ignored):

* institutions: ``name`` (required), ``city``, ``kind``, ``website``, ``is_public``,
  ``licensed_student_sponsor``, ``dli_number``, ``ukprn``
* programmes: ``institution`` and ``country`` (required, to find the
  institution), ``name``, ``level``, ``duration_months`` (required), ``subject``,
  ``language``, ``tuition_amount``, ``tuition_currency``, ``tuition_period``, ``url``,
  ``post_study_work``, ``pgwp_eligible``

Rows are upserted and marked verified now, against the file's source. One bad
row doesn't stop the import: it is reported with its line number.
"""

import csv
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.catalogue.models import Institution, Programme
from apps.jobs.normalize import normalize_name
from apps.sources.models import Source


def _bool(value):
    value = (value or "").strip().lower()
    return (
        True if value in ("1", "true", "yes", "y") else False if value in ("0", "false", "no", "n") else None
    )


def _decimal(value):
    try:
        return Decimal(str(value).replace(",", "").strip()) if str(value or "").strip() else None
    except InvalidOperation as exc:
        raise ValueError(f"not a number: {value!r}") from exc


class Command(BaseCommand):
    help = "Upsert institutions or programmes from an official CSV."

    def add_arguments(self, parser):
        parser.add_argument("--kind", required=True, choices=["institutions", "programmes"])
        parser.add_argument("--file", required=True)
        parser.add_argument("--source-url", required=True)
        parser.add_argument("--source-name", default="")
        parser.add_argument("--country", default="", help="Institutions: the country of every row.")
        parser.add_argument("--encoding", default="utf-8-sig")

    def handle(self, *args, **options):
        if options["kind"] == "institutions" and not options["country"]:
            raise CommandError("--country is required for institutions.")
        source, _ = Source.objects.get_or_create(
            url=options["source_url"],
            defaults={
                "name": options["source_name"] or options["source_url"],
                "kind": Source.Kind.OPEN_DATA,
                "country": options["country"].upper(),
            },
        )
        try:
            with open(options["file"], newline="", encoding=options["encoding"]) as handle:
                rows = list(csv.DictReader(handle))
        except OSError as exc:
            raise CommandError(f"Can't read {options['file']}: {exc}") from exc
        now = timezone.now()
        handler = self._institution if options["kind"] == "institutions" else self._programme
        done, errors = 0, []
        for line, row in enumerate(rows, start=2):
            try:
                with transaction.atomic():
                    handler({k.strip(): (v or "").strip() for k, v in row.items() if k}, source, now, options)
                done += 1
            except (ValueError, KeyError, Institution.DoesNotExist) as exc:
                errors.append(f"line {line}: {exc}")
        for error in errors[:20]:
            self.stderr.write(error)
        self.stdout.write(
            self.style.SUCCESS(f"{done} {options['kind']} imported; {len(errors)} rows skipped.")
        )

    @staticmethod
    def _sourced(source, now):
        return {
            "source": source,
            "verified_at": now,
            "recheck_after": now + timedelta(days=source.freshness_days),
        }

    def _institution(self, row, source, now, options):
        name = row["name"]
        if not name:
            raise ValueError("no name")
        country = options["country"].upper()
        identifiers = {"ukprn": row["ukprn"]} if row.get("ukprn") else {}
        Institution.objects.update_or_create(
            country=country,
            normalized_name=normalize_name(name),
            defaults={
                "name": name,
                "city": row.get("city", ""),
                "kind": row.get("kind") or Institution.Kind.UNIVERSITY,
                "website": row.get("website", ""),
                "is_public": _bool(row.get("is_public")),
                "licensed_student_sponsor": _bool(row.get("licensed_student_sponsor")),
                "dli_number": row.get("dli_number", ""),
                "identifiers": identifiers,
                **self._sourced(source, now),
            },
        )

    def _programme(self, row, source, now, options):
        institution = Institution.objects.get(
            country=row["country"].upper(), normalized_name=normalize_name(row["institution"])
        )
        level = row["level"]
        if level not in Programme.Level.values:
            raise ValueError(f"unknown level {level!r}")
        Programme.objects.update_or_create(
            institution=institution,
            name=row["name"],
            level=level,
            defaults={
                "subject": row.get("subject", ""),
                "language": (row.get("language") or "en")[:2],
                "duration_months": int(row["duration_months"]),
                "tuition_amount": _decimal(row.get("tuition_amount")),
                "tuition_currency": (row.get("tuition_currency") or "").upper(),
                "tuition_period": row.get("tuition_period") or Programme.Period.YEAR,
                "url": row.get("url", ""),
                "post_study_work": _bool(row.get("post_study_work")),
                "pgwp_eligible": _bool(row.get("pgwp_eligible")),
                **self._sourced(source, now),
            },
        )
