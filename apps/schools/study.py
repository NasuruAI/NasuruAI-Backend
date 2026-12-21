"""The study-search view of an agency programme, worked out from its own fields.

Study search (``apps.catalogue``) reads ``Programme.study_level``, ``language``
and ``duration_months``. Most programmes come from ApplyBoard (by
``import_applyboard``) with a precise level and length in
``attributes["applyboard"]``; others are typed in by staff with the agency's
coarser level and a free-text language. :func:`fill` maps either onto what
search needs, so every programme in the one table shows in search without a
copy.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Programme

BATCH = 1000

#: ApplyBoard's own level, the most precise we have.
APPLYBOARD_LEVELS: dict[str, str] = {
    "certificate": "diploma",
    "diploma": "diploma",
    "advanced_diploma": "diploma",
    "post_graduate_certificate": "diploma",
    "post_graduate_diploma": "diploma",
    "3_year_bachelors": "bachelor",
    "topup_degree": "bachelor",
    "bachelors": "bachelor",
    "integrated_masters": "master",
    "masters_degree": "master",
    "doctoral_phd": "doctorate",
    "non_credential": "foundation",
}

#: The agency's coarser level, for programmes entered by hand. Secondary school
#: and language courses aren't study-abroad programmes, so they're left out.
SCHOOL_LEVELS: dict[str, str] = {
    "foundation": "foundation",
    "undergraduate": "bachelor",
    "postgraduate": "master",
    "doctorate": "doctorate",
    "vocational": "vocational",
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
    "spanish": "es",
    "nld": "nl",
    "dut": "nl",
    "dutch": "nl",
    "ita": "it",
    "italian": "it",
}

FIELDS = ("study_level", "language", "duration_months")


def applyboard(programme: Programme) -> dict:
    return (programme.attributes or {}).get("applyboard") or {}


def language_code(value: str) -> str | None:
    value = (value or "").strip().lower()
    if len(value) == 2 and value.isalpha():
        return value
    return LANGUAGES.get(value)


def study_level_of(programme: Programme) -> str:
    """ApplyBoard's level when it maps, else the agency level's; blank when it
    isn't a study-abroad programme at all."""
    return APPLYBOARD_LEVELS.get(str(applyboard(programme).get("program_level") or "")) or SCHOOL_LEVELS.get(
        programme.level, ""
    )


def duration_of(programme: Programme) -> int | None:
    """Months of study. The agency field when set, else ApplyBoard's programme
    length, which is in months (48 for a four-year bachelor's). On prod the
    agency field is empty for most Canadian, US and UK rows, and where both
    are set they agree in ~93% of rows."""
    if programme.duration_months:
        return programme.duration_months
    for key in ("max_length", "min_length"):
        try:
            months = int(applyboard(programme).get(key) or 0)
        except (TypeError, ValueError):
            continue
        if months > 0:
            return months
    return None


def fill(programme: Programme) -> list[str]:
    """Fill in what study search reads; returns the fields it changed.

    ApplyBoard's level always wins (a re-import may correct it); otherwise a
    level already set — by a researcher, say — is kept."""
    changed = []
    mapped = APPLYBOARD_LEVELS.get(str(applyboard(programme).get("program_level") or ""))
    level = mapped or programme.study_level or SCHOOL_LEVELS.get(programme.level, "")
    if level != programme.study_level:
        programme.study_level = level
        changed.append("study_level")
    language = language_code(programme.language_of_instruction)
    if language and language != programme.language:
        programme.language = language
        changed.append("language")
    duration = duration_of(programme)
    if duration != programme.duration_months:
        programme.duration_months = duration
        changed.append("duration_months")
    return changed


def refresh(programmes: Iterable[Programme]) -> int:
    """:func:`fill` rows written without ``save()`` (bulk imports); returns how
    many changed."""
    from .models import Programme

    dirty = [programme for programme in programmes if fill(programme)]
    Programme.objects.bulk_update(dirty, list(FIELDS), batch_size=BATCH)
    return len(dirty)
