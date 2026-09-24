"""The shape of every profile fact, and of what extraction may propose.

One schema per fact kind, validated on every write, so the rules engine and the
answer-pack builder can rely on the fields they read. The extraction schemas
extend them with where in the document each item was found — the candidate
confirms each item against that page (principles D2).
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PARTIAL_DATE = re.compile(r"^\d{4}(-(0[1-9]|1[0-2]))?$")

EducationLevel = Literal["secondary", "vocational", "diploma", "bachelor", "master", "doctorate", "other"]
LanguageLevel = Literal["native", "A1", "A2", "B1", "B2", "C1", "C2"]
TestName = Literal[
    "IELTS",
    "IELTS_UKVI",
    "TOEFL",
    "PTE",
    "DUOLINGO",
    "CELPIP",
    "TEF",
    "TCF",
    "GOETHE",
    "TELC",
    "TESTDAF",
    "OTHER",
]


def _check_partial_date(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    if not PARTIAL_DATE.match(value):
        raise ValueError("Use YYYY-MM or YYYY.")
    return value


def _check_country(value: str | None) -> str | None:
    if value in (None, ""):
        return None
    if not re.fullmatch(r"[A-Za-z]{2}", value):
        raise ValueError("Use a two-letter country code.")
    return value.upper()


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class WorkData(_Strict):
    title: str = Field(min_length=1, max_length=200)
    employer: str = Field(min_length=1, max_length=200)
    city: str | None = None
    country: str | None = Field(default=None, description="ISO 3166-1 alpha-2 when known")
    start: str | None = Field(default=None, description="YYYY-MM or YYYY")
    end: str | None = Field(default=None, description="YYYY-MM or YYYY; null if current")
    current: bool = False
    hours_per_week: int | None = Field(default=None, ge=1, le=100)
    duties: list[str] = Field(default_factory=list, max_length=40)
    skills: list[str] = Field(default_factory=list, max_length=60)

    @field_validator("start", "end")
    @classmethod
    def _dates(cls, value):
        return _check_partial_date(value)

    @field_validator("country")
    @classmethod
    def _country(cls, value):
        return _check_country(value)

    @model_validator(mode="after")
    def _ordered(self):
        if self.current and self.end:
            raise ValueError("A current role has no end date.")
        if self.start and self.end and self.end < self.start:
            raise ValueError("The end date is before the start date.")
        return self


class EducationData(_Strict):
    qualification: str = Field(min_length=1, max_length=200, description="As written, e.g. B.Sc. Statistics")
    level: EducationLevel
    field: str | None = None
    institution: str = Field(min_length=1, max_length=200)
    country: str | None = None
    start: str | None = None
    end: str | None = None
    grade: str | None = Field(
        default=None, description="Exactly as written, e.g. Second Class Upper, 4.21/5.00"
    )

    @field_validator("start", "end")
    @classmethod
    def _dates(cls, value):
        return _check_partial_date(value)

    @field_validator("country")
    @classmethod
    def _country(cls, value):
        return _check_country(value)


class CertificationData(_Strict):
    name: str = Field(min_length=1, max_length=200)
    issuer: str | None = None
    issued: str | None = None
    expires: str | None = None

    @field_validator("issued", "expires")
    @classmethod
    def _dates(cls, value):
        return _check_partial_date(value)


class ScoreComponent(_Strict):
    name: str = Field(min_length=1, max_length=40, description="e.g. listening")
    score: str = Field(min_length=1, max_length=20, description="As written, e.g. 8.0")


class TestScoreData(_Strict):
    test: TestName
    overall: str = Field(min_length=1, max_length=20, description="As written, e.g. 7.5, 110, B2")
    components: list[ScoreComponent] = Field(default_factory=list, max_length=10)
    taken: str | None = None

    @field_validator("taken")
    @classmethod
    def _dates(cls, value):
        return _check_partial_date(value)


class LanguageData(_Strict):
    language: str = Field(min_length=2, max_length=60)
    level: LanguageLevel


class SkillData(_Strict):
    name: str = Field(min_length=1, max_length=100)


FACT_SCHEMAS: dict[str, type[_Strict]] = {
    "work": WorkData,
    "education": EducationData,
    "certification": CertificationData,
    "test_score": TestScoreData,
    "language": LanguageData,
    "skill": SkillData,
}


def validate_fact(kind: str, data: dict) -> dict:
    """Validate ``data`` for ``kind`` and return the normalised dict."""
    schema = FACT_SCHEMAS.get(kind)
    if schema is None:
        raise ValueError(f"Unknown fact kind {kind!r}.")
    return schema.model_validate(data).model_dump(mode="json")


# --- What extraction may propose ----------------------------------------------
#
# Deliberately loose: the same field names as the fact schemas, but plain types
# and no validators. One malformed item (an impossible date, say) must not fail
# the whole extraction and re-run a paid model call. Each item is validated on
# its own by ``validate_fact`` when it becomes a fact; bad ones are dropped and
# counted, never guessed at.


class _Located(BaseModel):
    page: int | None = Field(description="1-based page the item appears on, if known")
    excerpt: str = Field(description="A short verbatim quote from the document supporting this item")


class ExtractedWork(_Located):
    title: str
    employer: str
    city: str | None
    country: str | None = Field(description="ISO 3166-1 alpha-2, or null")
    start: str | None = Field(description="YYYY-MM or YYYY, or null")
    end: str | None = Field(description="YYYY-MM or YYYY, or null when current or unknown")
    current: bool
    hours_per_week: int | None
    duties: list[str]
    skills: list[str]


class ExtractedEducation(_Located):
    qualification: str
    level: EducationLevel
    field: str | None
    institution: str
    country: str | None
    start: str | None
    end: str | None
    grade: str | None = Field(description="Exactly as written")


class ExtractedCertification(_Located):
    name: str
    issuer: str | None
    issued: str | None
    expires: str | None


class ExtractedScoreComponent(BaseModel):
    name: str
    score: str


class ExtractedTestScore(_Located):
    test: TestName
    overall: str
    components: list[ExtractedScoreComponent]
    taken: str | None


class ExtractedLanguage(_Located):
    language: str
    level: LanguageLevel


class ExtractedProfile(BaseModel):
    """Everything the model found. Each item becomes an unconfirmed fact."""

    work: list[ExtractedWork]
    education: list[ExtractedEducation]
    certifications: list[ExtractedCertification]
    test_scores: list[ExtractedTestScore]
    languages: list[ExtractedLanguage]
    skills: list[str]
