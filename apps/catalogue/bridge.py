"""Bring the agency's programme catalogue (``apps.schools``) into study search.

The agency's catalogue holds tens of thousands of programmes (imported from
ApplyBoard's public search by ``import_applyboard``). Study search reads this
app's own tables, which carry sources, intakes and entry requirements. This
module copies one into the other, idempotently:

* each school becomes an :class:`Institution` (matched by country and name);
* each programme becomes a :class:`Programme`, keyed by ``external_ref``;
* each intake date becomes an :class:`Intake`. Intakes are never deleted,
  because application cards point at them; a moved deadline is announced with
  ``deadline_changed`` so reminders reschedule.

A programme that is archived or deactivated in the agency catalogue is
deactivated here. Rows are attributed to the source they came from, and become
stale after the source's freshness window, so a candidate sees how old they are.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.candidates.models import DESTINATIONS
from apps.jobs.normalize import normalize_name
from apps.schools import models as schools
from apps.sources.models import Source

from .models import Institution, Intake, Programme
from .signals import deadline_changed

SOURCE_URL = "https://app.applyboard.com/search/"
REF_PREFIX = "schools:"
BATCH = 1000

#: ApplyBoard's own level, the most precise we have.
APPLYBOARD_LEVELS: dict[str, str] = {
    "certificate": Programme.Level.DIPLOMA,
    "diploma": Programme.Level.DIPLOMA,
    "advanced_diploma": Programme.Level.DIPLOMA,
    "post_graduate_certificate": Programme.Level.DIPLOMA,
    "post_graduate_diploma": Programme.Level.DIPLOMA,
    "3_year_bachelors": Programme.Level.BACHELOR,
    "topup_degree": Programme.Level.BACHELOR,
    "bachelors": Programme.Level.BACHELOR,
    "integrated_masters": Programme.Level.MASTER,
    "masters_degree": Programme.Level.MASTER,
    "doctoral_phd": Programme.Level.DOCTORATE,
    "non_credential": Programme.Level.FOUNDATION,
}

#: The agency's coarser level, for programmes entered by hand. Secondary school
#: and language courses aren't study-abroad programmes, so they're left out.
SCHOOL_LEVELS: dict[str, str] = {
    schools.Programme.Level.FOUNDATION: Programme.Level.FOUNDATION,
    schools.Programme.Level.UNDERGRADUATE: Programme.Level.BACHELOR,
    schools.Programme.Level.POSTGRADUATE: Programme.Level.MASTER,
    schools.Programme.Level.DOCTORATE: Programme.Level.DOCTORATE,
}

INSTITUTION_KINDS: dict[str, str] = {
    schools.School.Kind.UNIVERSITY: Institution.Kind.UNIVERSITY,
    schools.School.Kind.COLLEGE: Institution.Kind.COLLEGE,
}

#: ISO 639-2 codes ApplyBoard uses, and the names staff type, to ISO 639-1.
LANGUAGES: dict[str, str] = {
    "eng": "en",
    "english": "en",
    "deu": "de",
    "ger": "de",
    "german": "de",
    "fra": "fr",
    "fre": "fr",
    "french": "fr",
    "spa": "es",
    "nld": "nl",
    "dut": "nl",
    "ita": "it",
}


@dataclass
class SyncResult:
    institutions: int = 0
    created: int = 0
    updated: int = 0
    deactivated: int = 0
    intakes: int = 0
    skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str) -> None:
        self.skipped[reason] = self.skipped.get(reason, 0) + 1


def source() -> Source:
    found, _ = Source.objects.get_or_create(
        url=SOURCE_URL,
        defaults={
            "name": "ApplyBoard programme search",
            "publisher": "ApplyBoard",
            "kind": Source.Kind.API,
            "watch": False,
            "freshness_days": 30,
            "notes": "Programmes imported into the agency catalogue by import_applyboard.",
        },
    )
    return found


def _language(value: str) -> str:
    value = (value or "").strip().lower()
    if len(value) == 2:
        return value
    return LANGUAGES.get(value, "en")


def _level(programme: schools.Programme) -> str | None:
    applyboard = (programme.attributes or {}).get("applyboard") or {}
    return APPLYBOARD_LEVELS.get(str(applyboard.get("program_level") or "")) or SCHOOL_LEVELS.get(
        programme.level
    )


def _verified_at(programme: schools.Programme) -> datetime:
    stamp = ((programme.attributes or {}).get("applyboard") or {}).get("imported_at")
    parsed = parse_datetime(stamp) if isinstance(stamp, str) else None
    return parsed or programme.updated_at


def _date(value) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def duration_of(programme: schools.Programme) -> int | None:
    """Months of study. The agency field when set, else ApplyBoard's programme
    length, which is in months (48 for a four-year bachelor's). On prod the
    agency field is empty for most Canadian, US and UK rows, and where both
    are set they agree in ~93% of rows."""
    if programme.duration_months:
        return programme.duration_months
    applyboard = (programme.attributes or {}).get("applyboard") or {}
    for key in ("max_length", "min_length"):
        try:
            months = int(applyboard.get(key) or 0)
        except (TypeError, ValueError):
            continue
        if months > 0:
            return months
    return None


def intakes_for(programme: schools.Programme) -> dict[date, tuple[date | None, date | None]]:
    """``{starts_on: (applications_open, deadline)}`` from the agency record."""
    found: dict[date, tuple[date | None, date | None]] = {}
    applyboard = (programme.attributes or {}).get("applyboard") or {}
    for intake in applyboard.get("program_intakes") or []:
        if not isinstance(intake, dict):
            continue
        starts = _date(intake.get("startDate"))
        if starts is None:
            continue
        deadline = _date(intake.get("submissionDeadline"))
        found[starts] = (
            _date(intake.get("openDate")),
            deadline if deadline and deadline <= starts else None,
        )
    for value in programme.intakes or []:
        starts = _date(value)
        if starts is not None:
            found.setdefault(starts, (None, None))
    return found


def _institutions(country: str, school_rows: Iterable[schools.School], src: Source, result) -> dict:
    """``{school_id: Institution}``, creating the ones that don't exist yet."""
    existing = {i.normalized_name: i for i in Institution.objects.filter(country=country)}
    by_school: dict = {}
    new: dict[str, Institution] = {}
    now = timezone.now()
    for school in school_rows:
        key = normalize_name(school.name)
        if not key:
            continue
        institution = existing.get(key) or new.get(key)
        if institution is None:
            institution = Institution(
                name=school.name[:300],
                normalized_name=key,
                country=country,
                city=school.city[:120],
                kind=INSTITUTION_KINDS.get(school.kind, Institution.Kind.OTHER),
                website=school.website,
                identifiers={"school_id": str(school.pk)},
                source=src,
                verified_at=now,
                recheck_after=now + timedelta(days=src.freshness_days),
            )
            new[key] = institution
        by_school[school.pk] = institution
    Institution.objects.bulk_create(new.values(), batch_size=BATCH)
    result.institutions += len(new)
    return by_school


def _sync_intakes(wanted: dict[Programme, dict], result: SyncResult) -> list[dict]:
    """Create missing intakes and move changed dates; returns deadline changes."""
    existing: dict[tuple, Intake] = {
        (intake.programme_id, intake.starts_on): intake
        for intake in Intake.objects.filter(programme__in=[p.pk for p in wanted])
    }
    create, update, moved = [], [], []
    for programme, intakes in wanted.items():
        for starts, (opens, deadline) in intakes.items():
            current = existing.get((programme.pk, starts))
            if current is None:
                create.append(
                    Intake(programme=programme, starts_on=starts, applications_open=opens, deadline=deadline)
                )
                continue
            if (current.applications_open, current.deadline) == (opens, deadline):
                continue
            if current.deadline != deadline:
                moved.append({"intake_id": current.pk, "old": current.deadline, "new": deadline})
            current.applications_open, current.deadline = opens, deadline
            update.append(current)
    Intake.objects.bulk_create(create, batch_size=BATCH)
    Intake.objects.bulk_update(update, ["applications_open", "deadline"], batch_size=BATCH)
    result.intakes += len(create)
    return moved


def _announcer(change: dict):
    def announce() -> None:
        deadline_changed.send(sender=Intake, **change)

    return announce


def sync_country(country: str, result: SyncResult | None = None) -> SyncResult:
    result = result or SyncResult()
    src = source()
    rows = list(
        schools.Programme.objects.filter(school__country__iso_code=country)
        .select_related("school")
        .order_by("pk")
    )
    live = [
        p
        for p in rows
        if p.is_active and p.archived_at is None and p.school.is_active and p.school.archived_at is None
    ]
    with transaction.atomic():
        institutions = _institutions(country, {p.school_id: p.school for p in live}.values(), src, result)
        existing = {
            p.external_ref: p
            for p in Programme.objects.filter(
                external_ref__startswith=REF_PREFIX, institution__country=country
            )
        }
        create, update, wanted, seen = [], [], {}, set()
        fields = [
            "institution",
            "name",
            "level",
            "language",
            "duration_months",
            "tuition_amount",
            "tuition_currency",
            "tuition_period",
            "is_active",
            "source",
            "verified_at",
            "recheck_after",
        ]
        for agency in live:
            level = _level(agency)
            if level is None:
                result.skip("not a study programme (school or language course)")
                continue
            duration = duration_of(agency)
            if duration is None:
                result.skip("no duration")
                continue
            institution = institutions.get(agency.school_id)
            if institution is None:
                result.skip("school has no name")
                continue
            ref = f"{REF_PREFIX}{agency.pk}"
            seen.add(ref)
            verified = _verified_at(agency)
            values = {
                "institution": institution,
                "name": agency.name[:300],
                "level": level,
                "language": _language(agency.language_of_instruction),
                "duration_months": min(duration, 32767),
                "tuition_amount": agency.tuition_amount,
                "tuition_currency": (agency.tuition_currency or "")[:3].upper(),
                "tuition_period": Programme.Period.YEAR,
                "is_active": True,
                "source": src,
                "verified_at": verified,
                "recheck_after": verified + timedelta(days=src.freshness_days),
            }
            programme = existing.get(ref)
            if programme is None:
                programme = Programme(external_ref=ref, **values)
                create.append(programme)
            else:
                for name, value in values.items():
                    setattr(programme, name, value)
                update.append(programme)
            wanted[programme] = intakes_for(agency)
        Programme.objects.bulk_create(create, batch_size=BATCH)
        Programme.objects.bulk_update(update, fields, batch_size=BATCH)
        gone = [p for ref, p in existing.items() if ref not in seen and p.is_active]
        for programme in gone:
            programme.is_active = False
        Programme.objects.bulk_update(gone, ["is_active"], batch_size=BATCH)
        moved = _sync_intakes(wanted, result)
        for change in moved:
            transaction.on_commit(_announcer(change))
    result.created += len(create)
    result.updated += len(update)
    result.deactivated += len(gone)
    return result


def sync(countries: Iterable[str] | None = None) -> SyncResult:
    result = SyncResult()
    for country in countries or DESTINATIONS:
        sync_country(country.upper(), result)
    return result
