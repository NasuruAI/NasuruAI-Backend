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

Both go into the agency's tables (``apps.schools``), which study search reads:
an institution is matched to an existing school by country and name, so an
official list (say Canada's DLIs) enriches the schools already there.
Programmes are marked verified now, against the file's source. One bad row
doesn't stop the import: it is reported with its line number.
"""

import csv
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.text import slugify

from apps.jobs.normalize import normalize_name
from apps.schools.models import Country, Programme, School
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
        self._schools: dict[str, dict[str, School]] = {}
        handler = self._institution if options["kind"] == "institutions" else self._programme
        done, errors = 0, []
        for line, row in enumerate(rows, start=2):
            try:
                with transaction.atomic():
                    handler({k.strip(): (v or "").strip() for k, v in row.items() if k}, source, now, options)
                done += 1
            except (ValueError, KeyError, IntegrityError) as exc:
                errors.append(f"line {line}: {exc}")
        for error in errors[:20]:
            self.stderr.write(error)
        self.stdout.write(
            self.style.SUCCESS(f"{done} {options['kind']} imported; {len(errors)} rows skipped.")
        )

    def _country_schools(self, country: str) -> dict[str, School]:
        """``{normalized name: School}`` for one country, loaded once."""
        if country not in self._schools:
            self._schools[country] = {
                normalize_name(school.name): school
                for school in School.objects.filter(country__iso_code=country, archived_at__isnull=True)
            }
        return self._schools[country]

    @staticmethod
    def _unique_slug(name: str) -> str:
        base = slugify(name)[:190] or "school"
        slug, n = base, 1
        while School.objects.filter(slug=slug).exists():
            n += 1
            slug = f"{base}-{n}"
        return slug

    def _institution(self, row, source, now, options):
        name = row["name"]
        if not name:
            raise ValueError("no name")
        code = options["country"].upper()
        key = normalize_name(name)
        school = self._country_schools(code).get(key)
        if school is None:
            country = Country.objects.filter(iso_code=code).first() or Country.objects.create(
                iso_code=code, name=code
            )
            school = School(name=name[:200], slug=self._unique_slug(name), country=country)
            self._country_schools(code)[key] = school
        kind = row.get("kind") or ""
        if kind in School.Kind.values:
            school.kind = kind
        school.city = row.get("city") or school.city
        school.website = row.get("website") or school.website
        for field in ("is_public", "licensed_student_sponsor"):
            value = _bool(row.get(field))
            if value is not None:
                setattr(school, field, value)
        school.dli_number = row.get("dli_number") or school.dli_number
        if row.get("ukprn"):
            school.attributes = {**(school.attributes or {}), "ukprn": row["ukprn"]}
        school.save()

    def _programme(self, row, source, now, options):
        school = self._country_schools(row["country"].upper()).get(normalize_name(row["institution"]))
        if school is None:
            raise ValueError(f"no institution {row['institution']!r} in {row['country']}")
        level = row["level"]
        if level not in Programme.StudyLevel.values:
            raise ValueError(f"unknown level {level!r}")
        language = (row.get("language") or "en")[:2].lower()
        Programme.objects.update_or_create(
            school=school,
            name=row["name"][:200],
            study_level=level,
            defaults={
                "subject": row.get("subject", ""),
                "language": language,
                "language_of_instruction": language,
                "duration_months": int(row["duration_months"]),
                "tuition_amount": _decimal(row.get("tuition_amount")),
                "tuition_currency": (row.get("tuition_currency") or "").upper(),
                "tuition_period": row.get("tuition_period") or Programme.Period.YEAR,
                "url": row.get("url", ""),
                "post_study_work": _bool(row.get("post_study_work")),
                "pgwp_eligible": _bool(row.get("pgwp_eligible")),
                "source": source,
                "verified_at": now,
                "recheck_after": now + timedelta(days=source.freshness_days),
            },
        )
