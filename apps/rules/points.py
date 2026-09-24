"""Points calculators: Canada CRS, Germany Opportunity Card, UK Skilled Worker (PRD M1-10).

Design:

* **Tables are data** (``PointsScheme``), versioned and sourced like rules;
  these functions only apply them.
* **Two steps.** ``inputs_from_profile`` turns the confirmed profile into plain
  inputs *and says what it had to assume*; ``calculate`` scores inputs. The
  public free tools call ``calculate`` with typed-in inputs; what-if sliders
  merge overrides into the candidate's inputs. Same arithmetic everywhere.
* **Every point is explained.** Each breakdown line names the factor, the
  points, the maximum and the basis ("IELTS listening 8.0 → CLB 9").
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Literal

from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict, Field

from .models import PointsScheme, Route, RuleVersion

Scheme = PointsScheme.Scheme
ABILITIES = ("listening", "reading", "writing", "speaking")
CEFR_ORDER = ["A1", "A2", "B1", "B2", "C1", "C2"]


class NoScheme(LookupError):
    """No published table for this scheme today."""


@dataclass
class Line:
    factor: str
    points: int
    maximum: int | None = None
    basis: str = ""


@dataclass
class WhatIf:
    change: str
    overrides: dict
    total: int
    gain: int


@dataclass
class Result:
    scheme: str
    total: int
    threshold: int | None
    meets_threshold: bool | None
    lines: list[Line]
    assumptions: list[str] = field(default_factory=list)
    what_ifs: list[WhatIf] = field(default_factory=list)
    source_name: str = ""
    source_url: str = ""
    is_stale: bool = False
    inputs: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        return asdict(self)


def scheme_in_force(scheme: str, on: date | None = None) -> PointsScheme:
    on = on or timezone.localdate()
    found = (
        PointsScheme.objects.select_related("source")
        .filter(scheme=scheme, effective_from__lte=on)
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=on))
        .first()
    )
    if found is None:
        raise NoScheme(f"No {scheme} table is in force.")
    return found


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _band(table: dict[str, int], value: int) -> int:
    """Points for ``value`` from a table keyed by the lowest value of each band;
    values beyond the top band get the top band."""
    keys = sorted(int(k) for k in table)
    eligible = [k for k in keys if value >= k]
    return table[str(eligible[-1])] if eligible else 0


def _month_index(value: str | None, *, end: bool) -> int | None:
    if not value:
        return None
    month = int(value[5:7]) if len(value) >= 7 else (12 if end else 1)
    return int(value[:4]) * 12 + month - 1


def work_years(
    work: list[dict],
    *,
    today: date,
    country: str | None = None,
    exclude_country: str | None = None,
    within_years: int | None = None,
) -> int:
    """Whole years of confirmed work, overlaps counted once, optionally only
    in (or outside) one country and only within a recent window."""
    now = today.year * 12 + today.month - 1
    floor = now - within_years * 12 + 1 if within_years else None
    months: set[int] = set()
    for role in work:
        if country and role.get("country") != country:
            continue
        if exclude_country and role.get("country") == exclude_country:
            continue
        start = _month_index(role.get("start"), end=False)
        finish = now if role.get("current") else _month_index(role.get("end"), end=True)
        if start is None or finish is None:
            continue
        low = max(start, floor) if floor is not None else start
        months.update(range(low, min(finish, now) + 1))
    return len(months) // 12


def ielts_to_clb(scores: dict[str, float], table: dict) -> dict[str, int]:
    clb = {}
    for ability in ABILITIES:
        score = scores.get(ability)
        level = 0
        if score is not None:
            for candidate_level in sorted((int(k) for k in table), reverse=True):
                if score >= table[str(candidate_level)][ability]:
                    level = candidate_level
                    break
        clb[ability] = level
    return clb


def _components(test: dict) -> dict[str, float]:
    parts = {}
    for component in test.get("components", []):
        name = (component.get("name") or "").strip().lower()
        try:
            parts[name] = float(component.get("score"))
        except (TypeError, ValueError):
            continue
    return parts


def _cefr(level: str | None) -> int:
    if level == "native":
        return len(CEFR_ORDER) + 1
    return CEFR_ORDER.index(level) + 1 if level in CEFR_ORDER else 0


def _language_level(languages: list[dict], name: str) -> str | None:
    best = None
    for entry in languages:
        if (entry.get("language") or "").strip().lower() == name and _cefr(entry.get("level")) > _cefr(best):
            best = entry.get("level")
    return best


# ---------------------------------------------------------------------------
# Canada CRS
# ---------------------------------------------------------------------------

POST_SECONDARY_ONE = {"one_year", "two_year", "bachelor"}
POST_SECONDARY_TWO = {"two_or_more", "master", "doctorate"}


def crs_inputs_from_profile(profile: dict, table: dict, today: date) -> tuple[dict, list[str]]:
    assumptions: list[str] = []
    questionnaire = profile["questionnaire"]
    married = questionnaire.get("marital_status") in ("married", "partnered")
    with_spouse = married and questionnaire.get("partner_accompanying") is not False
    if married and questionnaire.get("partner_accompanying") is None:
        assumptions.append("Your partner is assumed to come with you (scored on the 'with spouse' tables).")

    levels = [entry.get("level") for entry in profile["education"]]
    post_secondary = [
        lv for lv in levels if lv in ("diploma", "bachelor", "master", "doctorate", "vocational")
    ]
    education = "none"
    if "doctorate" in levels:
        education = "doctorate"
    elif "master" in levels:
        education = "master"
    elif "bachelor" in levels:
        education = "two_or_more" if len(post_secondary) >= 2 else "bachelor"
    elif "diploma" in levels:
        education = "two_year"
        assumptions.append(
            "A diploma is scored as a two-year programme; an OND or one-year certificate scores less."
        )
    elif "vocational" in levels:
        education = "one_year"
    elif "secondary" in levels:
        education = "secondary"
    if education not in ("none", "secondary"):
        assumptions.append(
            "Foreign education counts only with an Educational Credential Assessment (for example WES)."
        )

    first_language = None
    for test in profile["test_scores"]:
        if test.get("test") in ("IELTS", "IELTS_UKVI"):
            parts = _components(test)
            if not all(ability in parts for ability in ABILITIES):
                overall = (
                    float(test["overall"])
                    if str(test.get("overall", "")).replace(".", "", 1).isdigit()
                    else None
                )
                if overall is None:
                    continue
                parts = dict.fromkeys(ABILITIES, overall)
                assumptions.append(
                    "Only an overall IELTS band was given; each ability is assumed to equal it."
                )
            clb = ielts_to_clb(parts, table["ielts_to_clb"])
            if first_language is None or min(clb.values()) > min(first_language.values()):
                first_language = clb
            assumptions.append("Express Entry accepts IELTS General Training; Academic results don't count.")
        elif test.get("test") == "CELPIP":
            try:
                parts = _components(test) or dict.fromkeys(ABILITIES, float(test["overall"]))
            except (TypeError, ValueError):
                continue
            clb = {ability: min(int(parts.get(ability, 0)), 10) for ability in ABILITIES}
            if first_language is None or min(clb.values()) > min(first_language.values()):
                first_language = clb
    if first_language is None:
        assumptions.append("No English test on your profile: language points are zero until you add one.")
    if any(test.get("test") in ("TEF", "TCF") for test in profile["test_scores"]):
        assumptions.append("French test points aren't calculated yet; they can add up to 50.")

    canada_study = "none"
    for entry in profile["education"]:
        if entry.get("country") == "CA":
            canada_study = "3_plus" if entry.get("level") in ("bachelor", "master", "doctorate") else "1_2"
    assumptions.append("No sibling in Canada, no provincial nomination and no French skills are assumed.")
    if with_spouse:
        assumptions.append(
            "Your partner's education, language and Canadian work aren't on your profile: scored as zero."
        )

    inputs = {
        "age": questionnaire.get("age"),
        "with_spouse": with_spouse,
        "education": education,
        "first_language_clb": first_language,
        "second_language_nclc": None,
        "canadian_work_years": work_years(profile["work"], today=today, country="CA"),
        "foreign_work_years": work_years(profile["work"], today=today, exclude_country="CA", within_years=10),
        "canadian_study": canada_study,
        "sibling": False,
        "provincial_nomination": False,
        "spouse_education": "none",
        "spouse_language_clb": None,
        "spouse_canadian_work_years": 0,
    }
    if inputs["age"] is None:
        assumptions.append("Add your date of birth: age is worth up to 110 points.")
    return inputs, assumptions


def calculate_crs(inputs: dict, table: dict) -> tuple[int, list[Line]]:
    status = "spouse" if inputs.get("with_spouse") else "single"
    lines: list[Line] = []

    age = inputs.get("age")
    age_points = table["age"][status].get(str(age), 0) if age is not None else 0
    lines.append(
        Line("Age", age_points, 110 if status == "single" else 100, f"{age} years" if age else "unknown")
    )

    education = inputs.get("education") or "none"
    lines.append(
        Line(
            "Education", table["education"][status][education], 150 if status == "single" else 140, education
        )
    )

    first = inputs.get("first_language_clb") or dict.fromkeys(ABILITIES, 0)
    per_ability = table["first_language_per_ability"][status]
    language_points = sum(
        _band(per_ability, first.get(ability, 0)) if first.get(ability, 0) >= 4 else 0
        for ability in ABILITIES
    )
    basis = ", ".join(f"{ability} CLB {first.get(ability, 0)}" for ability in ABILITIES)
    lines.append(Line("First official language", language_points, 136 if status == "single" else 128, basis))

    second = inputs.get("second_language_nclc")
    if second:
        raw = sum(
            _band(table["second_language_per_ability"], second.get(a, 0)) if second.get(a, 0) >= 5 else 0
            for a in ABILITIES
        )
        lines.append(
            Line(
                "Second official language",
                min(raw, table["second_language_max"][status]),
                table["second_language_max"][status],
            )
        )

    canadian = min(int(inputs.get("canadian_work_years") or 0), 5)
    lines.append(
        Line(
            "Canadian work experience",
            table["canadian_work"][status][str(canadian)],
            80 if status == "single" else 70,
            f"{canadian} years",
        )
    )

    if status == "spouse":
        spouse_language = inputs.get("spouse_language_clb") or {}
        spouse_points = (
            table["spouse_education"][inputs.get("spouse_education") or "none"]
            + sum(
                _band(table["spouse_language_per_ability"], spouse_language.get(a, 0))
                if spouse_language.get(a, 0) >= 5
                else 0
                for a in ABILITIES
            )
            + table["spouse_canadian_work"][str(min(int(inputs.get("spouse_canadian_work_years") or 0), 5))]
        )
        lines.append(Line("Spouse or partner factors", spouse_points, 40))

    # Skill transferability
    transfer = table["transferability"]
    min_clb = min(first.get(ability, 0) for ability in ABILITIES)
    clb_band = "clb9" if min_clb >= 9 else ("clb7" if min_clb >= 7 else None)
    post_secondary = (
        "two_or_more_or_master"
        if education in POST_SECONDARY_TWO
        else ("one_year_plus" if education in POST_SECONDARY_ONE else None)
    )
    canadian_band = "2" if canadian >= 2 else ("1" if canadian == 1 else None)
    education_points = 0
    if post_secondary and clb_band:
        education_points += transfer["education_language"][clb_band][post_secondary]
    if post_secondary and canadian_band:
        education_points += transfer["education_canadian_work"][canadian_band][post_secondary]
    education_points = min(education_points, transfer["education_cap"])

    foreign = int(inputs.get("foreign_work_years") or 0)
    foreign_band = "3" if foreign >= 3 else ("1_2" if foreign >= 1 else None)
    foreign_points = 0
    if foreign_band and clb_band:
        foreign_points += transfer["foreign_work_language"][foreign_band][clb_band]
    if foreign_band and canadian_band:
        foreign_points += transfer["foreign_work_canadian_work"][foreign_band][canadian_band]
    foreign_points = min(foreign_points, transfer["foreign_work_cap"])
    lines.append(
        Line(
            "Skill transferability",
            min(education_points + foreign_points, transfer["total_cap"]),
            transfer["total_cap"],
            f"education {education_points}, foreign work {foreign_points} ({foreign} years)",
        )
    )

    extra = table["additional"]
    additional = 0
    if inputs.get("provincial_nomination"):
        additional += extra["provincial_nomination"]
    study = inputs.get("canadian_study")
    if study == "1_2":
        additional += extra["canadian_study_1_2"]
    elif study == "3_plus":
        additional += extra["canadian_study_3_plus"]
    if inputs.get("sibling"):
        additional += extra["sibling"]
    if second and min(second.get(a, 0) for a in ABILITIES) >= 7:
        additional += (
            extra["french_nclc7_english_clb5_plus"]
            if min_clb >= 5
            else extra["french_nclc7_english_clb4_or_less"]
        )
    lines.append(Line("Additional points", additional, 600))

    return sum(line.points for line in lines), lines


def crs_what_ifs(inputs: dict, table: dict, total: int) -> list[WhatIf]:
    options: list[tuple[str, dict[str, Any]]] = []
    first = inputs.get("first_language_clb") or dict.fromkeys(ABILITIES, 0)
    if min(first.values()) < 9:
        options.append(
            ("English at CLB 9 in every ability", {"first_language_clb": dict.fromkeys(ABILITIES, 9)})
        )
    if min(first.values()) < 10:
        options.append(
            ("English at CLB 10 in every ability", {"first_language_clb": dict.fromkeys(ABILITIES, 10)})
        )
    if inputs.get("education") not in ("master", "doctorate"):
        options.append(("A master's degree (assessed)", {"education": "master"}))
    if int(inputs.get("foreign_work_years") or 0) < 3:
        options.append(("Three years of skilled work", {"foreign_work_years": 3}))
    options.append(
        ("French at NCLC 7 in every ability", {"second_language_nclc": dict.fromkeys(ABILITIES, 7)})
    )
    if not inputs.get("provincial_nomination"):
        options.append(("A provincial nomination", {"provincial_nomination": True}))
    results = []
    for change, overrides in options:
        new_total, _ = calculate_crs({**inputs, **overrides}, table)
        if new_total > total:
            results.append(WhatIf(change, overrides, new_total, new_total - total))
    return sorted(results, key=lambda w: -w.gain)


# ---------------------------------------------------------------------------
# Germany Opportunity Card
# ---------------------------------------------------------------------------


def opportunity_inputs_from_profile(profile: dict, table: dict, today: date) -> tuple[dict, list[str]]:
    levels = {entry.get("level") for entry in profile["education"]}
    qualification = (
        "degree"
        if levels & {"bachelor", "master", "doctorate"}
        else ("vocational" if levels & {"vocational", "diploma"} else None)
    )
    assumptions = [
        "No recognition procedure is assumed; a partial recognition in Germany adds 4 points.",
        "No previous stay in Germany and no eligible partner are assumed.",
        "Your occupation isn't assumed to be on the shortage list.",
    ]
    return (
        {
            "qualification": qualification,
            "recognition": "none",
            "shortage_occupation": False,
            "years_last_five": work_years(profile["work"], today=today, within_years=5),
            "years_last_seven": work_years(profile["work"], today=today, within_years=7),
            "german": _language_level(profile["languages"], "german"),
            "english": _language_level(profile["languages"], "english"),
            "age": profile["questionnaire"].get("age"),
            "previous_stay": False,
            "partner_eligible": False,
        },
        assumptions,
    )


def calculate_opportunity(inputs: dict, table: dict) -> tuple[int, list[Line], list[str]]:
    lines: list[Line] = []
    unmet: list[str] = []
    if not inputs.get("qualification"):
        unmet.append("A university degree or a vocational qualification of at least two years.")
    if _cefr(inputs.get("german")) < 1 and _cefr(inputs.get("english")) < 4:
        unmet.append("German at A1 or English at B2.")

    lines.append(
        Line(
            "Partial recognition in Germany",
            table["partial_recognition"] if inputs.get("recognition") == "partial" else 0,
            table["partial_recognition"],
        )
    )
    lines.append(
        Line(
            "Qualification in a shortage occupation",
            table["shortage_occupation"] if inputs.get("shortage_occupation") else 0,
            table["shortage_occupation"],
        )
    )
    experience = table["experience"]
    if int(inputs.get("years_last_seven") or 0) >= 5:
        experience_points, basis = experience["five_in_last_seven"], "5+ years in the last 7"
    elif int(inputs.get("years_last_five") or 0) >= 2:
        experience_points, basis = experience["two_in_last_five"], "2+ years in the last 5"
    else:
        experience_points, basis = 0, "under 2 years in the last 5"
    lines.append(Line("Work experience", experience_points, experience["five_in_last_seven"], basis))
    german = inputs.get("german")
    lines.append(
        Line(
            "German",
            table["german"].get(german, 0) if german else 0,
            max(table["german"].values()),
            german or "none",
        )
    )
    english_bonus = table["english_c1_or_better"] if _cefr(inputs.get("english")) >= 5 else 0
    lines.append(
        Line(
            "English at C1 or better",
            english_bonus,
            table["english_c1_or_better"],
            inputs.get("english") or "none",
        )
    )
    age = inputs.get("age")
    age_points = (
        table["age"]["under_35"]
        if age is not None and age < 35
        else (table["age"]["35_to_40"] if age is not None and age <= 40 else 0)
    )
    lines.append(
        Line("Age", age_points, table["age"]["under_35"], f"{age}" if age is not None else "unknown")
    )
    lines.append(
        Line(
            "Previous stay in Germany",
            table["previous_stay_in_germany"] if inputs.get("previous_stay") else 0,
            table["previous_stay_in_germany"],
        )
    )
    lines.append(
        Line(
            "Partner also eligible",
            table["partner_also_eligible"] if inputs.get("partner_eligible") else 0,
            table["partner_also_eligible"],
        )
    )
    return sum(line.points for line in lines), lines, unmet


def opportunity_what_ifs(inputs: dict, table: dict, total: int) -> list[WhatIf]:
    options = [
        ("Partial recognition of your qualification", {"recognition": "partial"}),
        ("German at B1", {"german": "B1"}),
        ("German at B2", {"german": "B2"}),
        ("English at C1", {"english": "C1"}),
    ]
    results = []
    for change, overrides in options:
        new_total, _, _ = calculate_opportunity({**inputs, **overrides}, table)
        if new_total > total:
            results.append(WhatIf(change, overrides, new_total, new_total - total))
    return sorted(results, key=lambda w: -w.gain)


# ---------------------------------------------------------------------------
# UK Skilled Worker
# ---------------------------------------------------------------------------


def uk_salary_thresholds(table: dict, on: date) -> dict[str, float | None]:
    """Read the thresholds from the published rules, so they exist once."""
    route = Route.objects.filter(code=table["rule_route"]).first()
    found: dict[str, float | None] = dict.fromkeys(table["rule_keys"])
    if route is None:
        return found
    for name, key in table["rule_keys"].items():
        rule = (
            RuleVersion.objects.filter(
                route=route, key=key, status=RuleVersion.Status.PUBLISHED, effective_from__lte=on
            )
            .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=on))
            .first()
        )
        found[name] = float(rule.value) if rule and rule.value is not None else None
    return found


def uk_inputs_from_profile(profile: dict, table: dict, today: date) -> tuple[dict, list[str]]:
    english = _language_level(profile["languages"], "english")
    return (
        {
            "sponsored_offer": None,
            "skill_level_ok": None,
            "english_b2": _cefr(english) >= 4 if english else None,
            "salary": None,
            "age": profile["questionnaire"].get("age"),
        },
        ["No job offer is on your profile yet: the offer, skill-level and salary points need one."],
    )


def calculate_uk(inputs: dict, table: dict, thresholds: dict) -> tuple[int, list[Line]]:
    mandatory = table["mandatory"]
    lines = [
        Line(
            "Job offer from an approved sponsor",
            mandatory["sponsored_offer"] if inputs.get("sponsored_offer") else 0,
            mandatory["sponsored_offer"],
        ),
        Line(
            "Job at the required skill level",
            mandatory["skill_level"] if inputs.get("skill_level_ok") else 0,
            mandatory["skill_level"],
        ),
        Line(
            "English at B2",
            mandatory["english_b2"] if inputs.get("english_b2") else 0,
            mandatory["english_b2"],
        ),
    ]
    salary, age = inputs.get("salary"), inputs.get("age")
    general, new_entrant = thresholds.get("salary_general"), thresholds.get("salary_new_entrant")
    tradeable, basis = 0, "no salary yet"
    if salary is not None and general is not None and salary >= general:
        tradeable, basis = table["tradeable"]["salary_general"], f"≥ £{general:,.0f} general threshold"
    elif (
        salary is not None
        and new_entrant is not None
        and age is not None
        and age < 26
        and salary >= new_entrant
    ):
        tradeable, basis = table["tradeable"]["salary_new_entrant"], f"≥ £{new_entrant:,.0f} new-entrant rate"
    elif salary is not None:
        basis = "below the thresholds"
    lines.append(Line("Salary (tradeable)", tradeable, 20, basis))
    return sum(line.points for line in lines), lines


# ---------------------------------------------------------------------------
# Entry points
# ---------------------------------------------------------------------------


def calculate(
    scheme: str,
    inputs: dict,
    *,
    on: date | None = None,
    assumptions: list[str] | None = None,
    with_what_ifs: bool = True,
) -> Result:
    on = on or timezone.localdate()
    row = scheme_in_force(scheme, on)
    table = row.table
    what_ifs: list[WhatIf] = []
    unmet: list[str] = []
    threshold = None
    if scheme == Scheme.CA_CRS:
        total, lines = calculate_crs(inputs, table)
        if with_what_ifs:
            what_ifs = crs_what_ifs(inputs, table, total)
    elif scheme == Scheme.DE_OPPORTUNITY_CARD:
        total, lines, unmet = calculate_opportunity(inputs, table)
        threshold = table["threshold"]
        if with_what_ifs:
            what_ifs = opportunity_what_ifs(inputs, table, total)
    elif scheme == Scheme.GB_SKILLED_WORKER:
        total, lines = calculate_uk(inputs, table, uk_salary_thresholds(table, on))
        threshold = table["threshold"]
    else:  # pragma: no cover - guarded by NoScheme
        raise NoScheme(scheme)

    meets = None if threshold is None else (total >= threshold and not unmet)
    notes = list(assumptions or [])
    notes += [f"Required first: {item}" for item in unmet]
    return Result(
        scheme=scheme,
        total=total,
        threshold=threshold,
        meets_threshold=meets,
        lines=lines,
        assumptions=notes,
        what_ifs=what_ifs,
        source_name=row.source.name,
        source_url=row.source.url,
        is_stale=row.is_stale,
        inputs=inputs,
    )


INPUT_BUILDERS: dict[str, Callable[[dict, dict, date], tuple[dict, list[str]]]] = {
    Scheme.CA_CRS: crs_inputs_from_profile,
    Scheme.DE_OPPORTUNITY_CARD: opportunity_inputs_from_profile,
    Scheme.GB_SKILLED_WORKER: uk_inputs_from_profile,
}


def for_profile(
    scheme: str, profile: dict, overrides: dict | None = None, *, on: date | None = None
) -> Result:
    on = on or timezone.localdate()
    table = scheme_in_force(scheme, on).table
    inputs, assumptions = INPUT_BUILDERS[scheme](profile, table, on)
    if overrides:
        inputs = {**inputs, **validate_inputs(scheme, overrides, partial=True)}
        assumptions = [*assumptions, "This is a what-if: some inputs were changed from your profile."]
    return calculate(scheme, inputs, on=on, assumptions=list(dict.fromkeys(assumptions)))


# ---------------------------------------------------------------------------
# Input validation (public tools and what-if overrides)
# ---------------------------------------------------------------------------

Level = Literal["A1", "A2", "B1", "B2", "C1", "C2", "native"]
CrsEducation = Literal[
    "none", "secondary", "one_year", "two_year", "bachelor", "two_or_more", "master", "doctorate"
]


class _Inputs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Clb(_Inputs):
    listening: int = Field(ge=0, le=12)
    reading: int = Field(ge=0, le=12)
    writing: int = Field(ge=0, le=12)
    speaking: int = Field(ge=0, le=12)


class CrsInputs(_Inputs):
    age: int | None = Field(default=None, ge=0, le=100)
    with_spouse: bool = False
    education: CrsEducation = "none"
    first_language_clb: Clb | None = None
    second_language_nclc: Clb | None = None
    canadian_work_years: int = Field(default=0, ge=0, le=50)
    foreign_work_years: int = Field(default=0, ge=0, le=50)
    canadian_study: Literal["none", "1_2", "3_plus"] = "none"
    sibling: bool = False
    provincial_nomination: bool = False
    spouse_education: CrsEducation = "none"
    spouse_language_clb: Clb | None = None
    spouse_canadian_work_years: int = Field(default=0, ge=0, le=50)


class OpportunityInputs(_Inputs):
    qualification: Literal["degree", "vocational"] | None = None
    recognition: Literal["none", "partial"] = "none"
    shortage_occupation: bool = False
    years_last_five: int = Field(default=0, ge=0, le=5)
    years_last_seven: int = Field(default=0, ge=0, le=7)
    german: Level | None = None
    english: Level | None = None
    age: int | None = Field(default=None, ge=0, le=100)
    previous_stay: bool = False
    partner_eligible: bool = False


class UkInputs(_Inputs):
    sponsored_offer: bool | None = None
    skill_level_ok: bool | None = None
    english_b2: bool | None = None
    salary: float | None = Field(default=None, ge=0)
    age: int | None = Field(default=None, ge=0, le=100)


INPUT_SCHEMAS: dict[str, type[_Inputs]] = {
    Scheme.CA_CRS: CrsInputs,
    Scheme.DE_OPPORTUNITY_CARD: OpportunityInputs,
    Scheme.GB_SKILLED_WORKER: UkInputs,
}


def validate_inputs(scheme: str, data: dict, *, partial: bool = False) -> dict:
    """Full inputs (public tools) or a partial set (what-if overrides).
    Raises pydantic.ValidationError on unknown keys or out-of-range values."""
    model = INPUT_SCHEMAS[scheme].model_validate(data)
    return model.model_dump(exclude_unset=partial)
