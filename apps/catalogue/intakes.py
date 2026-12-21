"""Keep study intakes in step with the agency's programmes.

ApplyBoard gives each programme its intake dates (``attributes["applyboard"]
["program_intakes"]``) and staff may type more into ``Programme.intakes``. Study
search and application cards need them as :class:`Intake` rows, with deadlines,
so ``import_applyboard`` calls :func:`sync` after each import.

Intakes are never deleted, because application cards point at them; a moved
deadline is announced with ``deadline_changed`` so reminders reschedule.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date

from django.db import transaction

from apps.schools import study
from apps.schools.models import Programme

from .models import Intake
from .signals import deadline_changed

BATCH = 1000


def _date(value) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def intakes_for(programme: Programme) -> dict[date, tuple[date | None, date | None]]:
    """``{starts_on: (applications_open, deadline)}`` from the agency record."""
    found: dict[date, tuple[date | None, date | None]] = {}
    for intake in study.applyboard(programme).get("program_intakes") or []:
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


def _announcer(change: dict):
    def announce() -> None:
        deadline_changed.send(sender=Intake, **change)

    return announce


def sync_programmes(programmes: list[Programme]) -> int:
    """Create missing intakes and move changed dates; returns how many were made."""
    existing: dict[tuple, Intake] = {
        (intake.programme_id, intake.starts_on): intake
        for intake in Intake.objects.filter(programme__in=[p.pk for p in programmes])
    }
    create, update, moved = [], [], []
    for programme in programmes:
        for starts, (opens, deadline) in intakes_for(programme).items():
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
    for change in moved:
        transaction.on_commit(_announcer(change))
    return len(create)


def sync(countries: Iterable[str]) -> dict[str, int]:
    """After an import: fill each programme's study fields (bulk writes skip
    ``save()``) and its intakes, one country at a time."""
    totals = {"refreshed": 0, "intakes": 0}
    for country in countries:
        rows = list(Programme.objects.filter(school__country__iso_code=country.upper()).order_by("pk"))
        with transaction.atomic():
            totals["refreshed"] += study.refresh(rows)
            live = [p for p in rows if p.study_level and p.is_active and p.archived_at is None]
            for start in range(0, len(live), BATCH):
                totals["intakes"] += sync_programmes(live[start : start + BATCH])
    return totals
