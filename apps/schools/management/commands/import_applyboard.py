"""Import ApplyBoard schools and programmes from its public search endpoint.

    python manage.py import_applyboard
    python manage.py import_applyboard --country ca --level masters_degree

The endpoint caps individual result sets at 10,000 records. This command imports
the first 10,000 when a set reaches that cap and reports the affected partitions.
Run it again safely; source IDs are used for upserts.

Empty partitions are skipped. A shorter nonempty final page is imported with a
warning because the search result set can change during paging; short
intermediate pages still fail to avoid silently skipping records.
"""

import math
import time
import uuid
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

import requests
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.utils import timezone
from django.utils.text import slugify
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from apps.schools.models import Country, Programme, School

API_URL = "https://app.applyboard.com/api/content/search/v2/search"
SEARCH_URL = "https://app.applyboard.com/search/"
PAGE_SIZE = 100
MAX_PAGES = 100

DESTINATIONS = {
    "us": "United States",
    "ca": "Canada",
    "gb": "United Kingdom",
    "au": "Australia",
    "ie": "Ireland",
    "de": "Germany",
    "my": "Malaysia",
    "sg": "Singapore",
    "ae": "United Arab Emirates",
    "mt": "Malta",
    "es": "Spain",
}

PROGRAM_LEVELS = {
    "certificate": "Post-Secondary Certificate",
    "diploma": "Undergraduate Diploma",
    "advanced_diploma": "Undergraduate Advanced Diploma",
    "3_year_bachelors": "3-Year Bachelor's Degree",
    "topup_degree": "Top-up Degree",
    "bachelors": "4-Year Bachelor's Degree",
    "integrated_masters": "Integrated Masters",
    "post_graduate_certificate": "Postgraduate Certificate",
    "post_graduate_diploma": "Postgraduate Diploma",
    "masters_degree": "Master's Degree",
    "doctoral_phd": "Doctoral / PhD",
    "non_credential": "Non-Credential",
    **{f"grade_{grade}": f"Grade {grade}" for grade in range(1, 13)},
    "english": "English as Second Language (ESL)",
}

LEVEL_MAPPING = {
    "certificate": Programme.Level.UNDERGRADUATE,
    "diploma": Programme.Level.UNDERGRADUATE,
    "advanced_diploma": Programme.Level.UNDERGRADUATE,
    "3_year_bachelors": Programme.Level.UNDERGRADUATE,
    "topup_degree": Programme.Level.UNDERGRADUATE,
    "bachelors": Programme.Level.UNDERGRADUATE,
    "integrated_masters": Programme.Level.POSTGRADUATE,
    "post_graduate_certificate": Programme.Level.POSTGRADUATE,
    "post_graduate_diploma": Programme.Level.POSTGRADUATE,
    "masters_degree": Programme.Level.POSTGRADUATE,
    "doctoral_phd": Programme.Level.DOCTORATE,
    "non_credential": Programme.Level.FOUNDATION,
    **{f"grade_{grade}": Programme.Level.SECONDARY for grade in range(1, 13)},
    "english": Programme.Level.LANGUAGE,
}


def _as_date(value: str | None) -> date | None:
    return date.fromisoformat(value) if value else None


def _as_decimal(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"invalid tuition amount {value!r}") from exc
    if not amount.is_finite():
        raise ValueError(f"invalid tuition amount {value!r}")
    return amount


def _programme_level(value: str) -> str:
    try:
        return LEVEL_MAPPING[value]
    except KeyError as exc:
        raise ValueError(f"unknown ApplyBoard program level {value!r}") from exc


class Command(BaseCommand):
    help = "Import ApplyBoard schools and programmes; capped result partitions are reported."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--country", choices=DESTINATIONS, help="Import one destination only.")
        parser.add_argument(
            "--level", choices=PROGRAM_LEVELS, help="Import one ApplyBoard program level only."
        )
        parser.add_argument(
            "--start-country",
            choices=DESTINATIONS,
            help="Resume at this destination, after prior partitions have already been imported.",
        )
        parser.add_argument(
            "--start-level",
            choices=PROGRAM_LEVELS,
            help="Resume at this level within --start-country.",
        )
        parser.add_argument(
            "--start-page",
            type=int,
            default=1,
            help="Resume at this page within the starting partition (default: 1).",
        )
        parser.add_argument(
            "--delay",
            type=float,
            default=0.3,
            help="Seconds to wait between API requests (default: 0.3).",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not math.isfinite(options["delay"]) or options["delay"] < 0:
            raise CommandError("--delay must be a finite, non-negative number.")
        if options["start_page"] < 1:
            raise CommandError("--start-page must be at least 1.")
        if bool(options["start_country"]) != bool(options["start_level"]):
            raise CommandError("--start-country and --start-level must be supplied together.")
        if options["start_country"] and (options["country"] or options["level"]):
            raise CommandError("--start-country/--start-level cannot be combined with --country/--level.")
        if options["start_page"] > 1 and not options["start_country"]:
            raise CommandError("--start-page requires --start-country and --start-level.")

        countries: list[str] = [options["country"]] if options["country"] else list(DESTINATIONS)
        levels: list[str] = [options["level"]] if options["level"] else list(PROGRAM_LEVELS)
        partitions = [(country, level) for country in countries for level in levels]
        start_partition = None
        if options["start_country"]:
            start_partition = (options["start_country"], options["start_level"])
            if start_partition not in partitions:
                raise CommandError("The requested resume partition is not included in this import.")
            partitions = partitions[partitions.index(start_partition) :]
        session_id = uuid.uuid4().hex
        session = requests.Session()
        retry = Retry(
            total=5,
            connect=5,
            read=5,
            status=5,
            backoff_factor=1,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset({"GET"}),
            respect_retry_after_header=True,
        )
        session.mount("https://", HTTPAdapter(max_retries=retry))
        session.headers.update(
            {
                "Accept": "application/json",
                "Referer": SEARCH_URL,
                "User-Agent": "AgencyCatalogueImporter/1.0",
            }
        )

        first_pages: dict[tuple[str, str], list[dict[str, Any]]] = {}
        counts: dict[tuple[str, str], int] = {}
        query_metadata: dict[tuple[str, str], tuple[str, str]] = {}
        for country_code, level in partitions:
            partition = (country_code, level)
            query_metadata[partition] = (uuid.uuid4().hex, uuid.uuid4().hex)
            payload = self._fetch_page(
                session,
                country_code,
                level,
                1,
                query_metadata[partition][0],
                query_metadata[partition][1],
                session_id,
            )
            total = payload["meta"]["counts"]["total"]
            if not isinstance(total, int) or total < 0:
                raise CommandError(f"Invalid result count for {country_code}/{level}: {total!r}")
            if not isinstance(payload["data"], list):
                raise CommandError(f"Invalid result list for {country_code}/{level}.")
            counts[partition] = total
            first_pages[partition] = payload["data"]
            if options["delay"]:
                time.sleep(options["delay"])

        country_records: dict[str, Country] = {
            country_code: Country.objects.get_or_create(
                iso_code=country_code.upper(),
                defaults={"name": DESTINATIONS[country_code]},
            )[0]
            for country_code in dict.fromkeys(country for country, _ in partitions)
        }
        capped = sorted(partition for partition, total in counts.items() if total >= PAGE_SIZE * MAX_PAGES)
        records = 0
        school_cache: dict[tuple[str, str], School] = {}
        schools_seen: set[Any] = set()
        programmes_seen: set[Any] = set()

        for partition in partitions:
            total = counts[partition]
            country_code, level = partition
            page_count = min((total + PAGE_SIZE - 1) // PAGE_SIZE, MAX_PAGES)
            if page_count == 0:
                continue
            first_page = options["start_page"] if partition == start_partition else 1
            if first_page > page_count:
                raise CommandError(
                    f"Resume page {first_page} exceeds {country_code}/{level}'s last page {page_count}."
                )
            for page_number in range(first_page, page_count + 1):
                if page_number == 1:
                    rows = first_pages[partition]
                else:
                    rows = self._fetch_page(
                        session,
                        country_code,
                        level,
                        page_number,
                        query_metadata[partition][0],
                        query_metadata[partition][1],
                        session_id,
                    )["data"]
                    if options["delay"]:
                        time.sleep(options["delay"])

                expected_rows = min(PAGE_SIZE, total - (page_number - 1) * PAGE_SIZE)
                if len(rows) != expected_rows:
                    if page_number == page_count and 0 < len(rows) < expected_rows:
                        self.stderr.write(
                            self.style.WARNING(
                                f"CHANGING RESULT SET: {country_code}/{level}, final page "
                                f"{page_number} returned {len(rows)} of {expected_rows} expected "
                                "records; importing the available records and continuing."
                            )
                        )
                    else:
                        raise CommandError(
                            f"Unexpected row count for {country_code}/{level}, page {page_number}: "
                            f"expected {expected_rows}, received {len(rows)}."
                        )

                with transaction.atomic():
                    for row in rows:
                        try:
                            school, programme = self._import_programme(
                                row,
                                country_records[country_code],
                                level,
                                school_cache,
                            )
                        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
                            record_id = row.get("id", "<missing>") if isinstance(row, dict) else "<invalid>"
                            raise CommandError(
                                f"Invalid ApplyBoard record {record_id} in {country_code}/{level}, "
                                f"page {page_number}: {exc}"
                            ) from exc
                        schools_seen.add(school.pk)
                        programmes_seen.add(programme.pk)
                        records += 1

                self.stdout.write(f"{country_code}/{level}: page {page_number}/{page_count}")

        self.stdout.write(
            self.style.SUCCESS(
                f"Imported {records} program records across {len(schools_seen)} schools "
                f"and {len(programmes_seen)} unique programmes."
            )
        )
        # Study search reads these same programmes; fill in what it needs (bulk
        # writes skip save()) and their intake dates.
        from apps.candidates.models import DESTINATIONS as STUDY_DESTINATIONS
        from apps.catalogue import intakes

        synced = intakes.sync(
            code.upper()
            for code in dict.fromkeys(c for c, _ in partitions)
            if code.upper() in STUDY_DESTINATIONS
        )
        self.stdout.write(
            f"Study search: {synced['refreshed']} programmes updated, {synced['intakes']} intakes added."
        )

        total_partitions = len(DESTINATIONS) * len(PROGRAM_LEVELS)
        if len(counts) != total_partitions:
            self.stderr.write(
                self.style.WARNING(
                    f"SUBSET IMPORT: queried {len(counts)} of {total_partitions} "
                    "destination/level partitions."
                )
            )
        if capped:
            capped_summary = ", ".join(f"{country}/{level}" for country, level in capped)
            self.stderr.write(
                self.style.WARNING(
                    "INCOMPLETE: ApplyBoard reports 10,000 results for these partitions, "
                    f"which is the endpoint's page cap: {capped_summary}. Only the first 10,000 "
                    "records per partition were imported."
                )
            )

    def _fetch_page(
        self,
        session: requests.Session,
        country_code: str,
        level: str,
        page_number: int,
        request_id: str,
        query_id: str,
        session_id: str,
    ) -> dict[str, Any]:
        params: dict[str, str | int] = {
            "meta[rnd]": request_id,
            "meta[query_id]": query_id,
            "meta[session_id]": session_id,
            "filter[backlog_limit]": 0,
            "filter[locations]": country_code,
            "filter[levels]": level,
            "sort": "-success_score",
            "filter[study_gap]": 0,
            "page[number]": page_number,
            "page[size]": PAGE_SIZE,
        }
        try:
            response = session.get(API_URL, params=params, timeout=60)
            response.raise_for_status()
            payload = response.json()
        except ValueError as exc:
            raise CommandError(
                f"ApplyBoard returned invalid JSON for {country_code}/{level}, page {page_number}."
            ) from exc
        except requests.RequestException as exc:
            raise CommandError(
                f"ApplyBoard request failed for {country_code}/{level}, page {page_number}: {exc}"
            ) from exc

        if not isinstance(payload, dict) or not isinstance(payload.get("meta"), dict):
            raise CommandError(f"Invalid ApplyBoard response for {country_code}/{level}, page {page_number}.")
        if not isinstance(payload["meta"].get("counts"), dict) or not isinstance(
            payload["meta"]["counts"].get("total"), int
        ):
            raise CommandError(f"ApplyBoard omitted its result count for {country_code}/{level}.")
        if not isinstance(payload.get("data"), list):
            raise CommandError(f"ApplyBoard omitted its data list for {country_code}/{level}.")
        return payload

    def _import_programme(
        self,
        row: dict[str, Any],
        country: Country,
        level: str,
        school_cache: dict[tuple[str, str], School] | None = None,
    ) -> tuple[School, Programme]:
        external_id = str(row["id"])
        attributes = row["attributes"]
        if str(attributes["id"]) != external_id:
            raise ValueError(f"record ID {external_id!r} does not match attribute ID {attributes['id']!r}")
        source_level = attributes["programLevel"]
        _programme_level(source_level)
        if source_level != level:
            raise ValueError(f"response level {source_level!r} does not match requested level {level!r}")
        source_school = attributes["school"]
        if source_school["countryCode"].lower() != country.iso_code.lower():
            raise ValueError(
                f"response country {source_school['countryCode']!r} does not match "
                f"requested country {country.iso_code.lower()!r}"
            )
        school_id = str(source_school["id"])
        school_slug = slugify(f"applyboard-{country.iso_code.lower()}-{school_id}")[:200]
        cache_key = (country.iso_code, school_id)
        school = school_cache.get(cache_key) if school_cache is not None else None
        if school is None:
            school = School.objects.filter(slug=school_slug).first()
            if school is None:
                school = School(country=country, slug=school_slug)
            school_data = {
                "school_id": school_id,
                "name": source_school["name"],
                "city": source_school.get("city", ""),
                "slug": source_school.get("slug", ""),
                "province": source_school.get("province", ""),
                "logo_url": source_school.get("logoThumbnailUrl", ""),
                "source_url": SEARCH_URL,
                "imported_at": timezone.now().isoformat(),
            }
            school.name = source_school["name"][:200]
            school.city = (source_school.get("city") or "")[:100]
            school.kind = School.Kind.OTHER
            school.attributes = {
                **(school.attributes or {}),
                "applyboard": {
                    **(school.attributes or {}).get("applyboard", {}),
                    **school_data,
                },
            }
            school.save()
            if school_cache is not None:
                school_cache[cache_key] = school

        intakes = attributes.get("programIntakes") or []
        intake_dates = [intake["startDate"] for intake in intakes if intake.get("startDate")]
        opens_dates = [
            parsed for intake in intakes if (parsed := _as_date(intake.get("openDate"))) is not None
        ]
        deadline_dates = [
            parsed for intake in intakes if (parsed := _as_date(intake.get("submissionDeadline"))) is not None
        ]
        program_data = {
            "program_id": external_id,
            "name": attributes["name"],
            "slug": attributes.get("slug", ""),
            "short_name": attributes.get("shortName", ""),
            "program_level": source_level,
            "program_level_label": PROGRAM_LEVELS[source_level],
            "min_length": attributes.get("minLength"),
            "max_length": attributes.get("maxLength"),
            "program_intakes": intakes,
            "tags": attributes.get("tags") or [],
            "application_fee": attributes.get("applicationFee"),
            "application_enabled": attributes.get("abAppCreationEnabled"),
            "success_score": attributes.get("successScore"),
            "source_url": SEARCH_URL,
            "imported_at": timezone.now().isoformat(),
        }

        programme_slug = f"applyboard-{external_id}"
        programme = Programme.objects.filter(school=school, slug=programme_slug).first()
        if programme is None:
            programme = Programme(school=school, slug=programme_slug)
        programme.name = attributes["name"][:200]
        programme.level = _programme_level(source_level)
        min_length = attributes.get("minLength")
        programme.duration_months = (
            min_length
            if isinstance(min_length, int) and not isinstance(min_length, bool) and min_length > 0
            else None
        )
        programme.tuition_amount = _as_decimal(attributes.get("tuition"))
        programme.tuition_currency = (attributes.get("currency") or "")[:3].upper()
        programme.language_of_instruction = attributes.get("languageOfInstructionCode") or ""
        programme.intakes = intake_dates
        today = timezone.localdate()
        upcoming_opens = [value for value in opens_dates if value >= today]
        upcoming_deadlines = [value for value in deadline_dates if value >= today]
        programme.application_opens = min(upcoming_opens) if upcoming_opens else None
        programme.application_deadline = min(upcoming_deadlines) if upcoming_deadlines else None
        programme.attributes = {
            **(programme.attributes or {}),
            "applyboard": {
                **(programme.attributes or {}).get("applyboard", {}),
                **program_data,
            },
        }
        programme.save()
        return school, programme
