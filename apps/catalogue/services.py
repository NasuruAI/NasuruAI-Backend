"""Programme search for a candidate: admissibility, cost in naira, outcome
flags and scholarships (M4-1–M4-5, US-401, US-403).

* **Admissibility** checks each stated requirement against confirmed facts:
  pass, fail, or unknown (we don't have it, or only the university can
  judge). Any fail → not admissible (hidden by default, and counted); any
  unknown → maybe; all pass → admissible.
* **Cost** = tuition for the programme's length + the study route's costs
  (visa, health, living) from the researcher-maintained ``RouteCost`` rows,
  each converted to naira with its rate and date. Proof of funds (e.g. the
  German blocked account) is shown apart: it must be shown, not spent.
  "After scholarships" subtracts only *automatic* awards; competitive ones are
  listed as what they could save if won.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from django.db.models import F, Prefetch, Q
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.candidates.models import ProfileFact
from apps.pathways.models import RouteCost
from apps.rules.models import Route
from apps.schools.models import Programme
from apps.sources import fx

from . import grades
from .models import Intake, Requirement, Scholarship

LEVEL_RANK: dict[str | None, int] = {
    "secondary": 1,
    "vocational": 2,
    "other": 2,
    "diploma": 3,
    "foundation": 3,
    "bachelor": 4,
    "master": 5,
    "doctorate": 6,
}
CEFR = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}
ENGLISH_TESTS = ("IELTS", "IELTS_UKVI", "TOEFL", "PTE", "DUOLINGO", "CELPIP")
MAX_SCORED = 500


# ---------------------------------------------------------------------------
# The candidate, prepared once per search
# ---------------------------------------------------------------------------


@dataclass
class Applicant:
    nationalities: set[str] = field(default_factory=set)
    top_level: int = 0
    has_education: bool = False
    degree: dict | None = None
    converted: grades.Converted | None = None
    english: dict[str, Decimal] = field(default_factory=dict)
    english_native: bool = False
    german: int = 0
    fields: list[str] = field(default_factory=list)
    months_experience: int = 0
    has_work: bool = False


def _number(text: str) -> Decimal | None:
    try:
        return Decimal(str(text).strip())
    except Exception:  # noqa: BLE001 - "B2" or "7.5 (overall)": not a plain number
        return None


def applicant_for(candidate) -> Applicant:
    facts = candidate.facts.filter(status=ProfileFact.Status.CONFIRMED)
    questionnaire = candidate_services.get_questionnaire(candidate)
    applicant = Applicant(
        nationalities={n for n in [questionnaire.nationality, questionnaire.second_nationality] if n}
    )
    work = []
    for fact in facts:
        data = fact.data
        if fact.kind == "education":
            applicant.has_education = True
            rank = LEVEL_RANK.get(data.get("level"), 0)
            applicant.fields.append(f"{data.get('field') or ''} {data.get('qualification') or ''}".lower())
            if rank > applicant.top_level:
                applicant.top_level = rank
            if rank >= LEVEL_RANK["bachelor"] and (
                applicant.degree is None or rank >= LEVEL_RANK.get(applicant.degree.get("level"), 0)
            ):
                applicant.degree = data
        elif fact.kind == "test_score" and data.get("test") in ENGLISH_TESTS:
            score = _number(data.get("overall", ""))
            if score is not None:
                test = "IELTS" if data["test"] == "IELTS_UKVI" else data["test"]
                applicant.english[test] = max(score, applicant.english.get(test, Decimal("0")))
        elif fact.kind == "language":
            name = data.get("language", "").strip().lower()
            if name in ("english",) and data.get("level") == "native":
                applicant.english_native = True
            if name in ("german", "deutsch"):
                applicant.german = max(applicant.german, CEFR.get(data.get("level"), 0))
        elif fact.kind == "work":
            applicant.has_work = True
            work.append(data)
    applicant.months_experience = candidate_services.months_of_experience(work)
    if applicant.degree is not None:
        applicant.converted = grades.convert(applicant.degree.get("grade"))
    return applicant


# ---------------------------------------------------------------------------
# Admissibility
# ---------------------------------------------------------------------------


def _check(requirement: Requirement, applicant: Applicant) -> tuple[str, str]:
    kind, value = requirement.kind, requirement.value
    K = Requirement.Kind
    if kind == K.PRIOR_LEVEL:
        if not applicant.has_education:
            return "unknown", "Add your education to check this."
        needed = LEVEL_RANK.get(str(value), 0)
        return (
            ("pass", "You have the qualification needed.")
            if applicant.top_level >= needed
            else ("fail", f"Needs a {value} degree or equivalent first.")
        )
    if kind in (K.UK_CLASS, K.GERMAN_GRADE):
        converted = applicant.converted
        if converted is None or (converted.uk_class is None and converted.german_grade is None):
            return "unknown", "Add your degree result (class or CGPA) to check this."
        if kind == K.UK_CLASS:
            met = grades.meets_uk_class(converted.uk_class, str(value))
            label = grades.UK_LABELS.get(str(value), str(value))
            if met is None:
                return "unknown", "We couldn't read your degree class."
            return (
                "pass" if met else "fail"
            ), f"Needs {label}; yours converts to {grades.UK_LABELS[converted.uk_class]}."
        met = grades.meets_german_grade(converted.german_grade, Decimal(str(value)))
        if met is None:
            return "unknown", "We couldn't convert your grade."
        return (
            "pass" if met else "fail"
        ), f"Needs {value} or better; yours converts to {converted.german_grade}."
    if kind == K.ENGLISH_TEST:
        minimums = {("IELTS" if t == "IELTS_UKVI" else t): Decimal(str(v)) for t, v in (value or {}).items()}
        taken = {t: s for t, s in applicant.english.items() if t in minimums}
        if not taken:
            return "unknown", "Needs " + " or ".join(
                f"{t} {v}" for t, v in minimums.items()
            ) + ". Add a test result, or ask whether they waive it for a degree taught in English."
        if any(score >= minimums[t] for t, score in taken.items()):
            return "pass", "Your English test meets it."
        return "fail", "Your score is below " + " / ".join(f"{t} {minimums[t]}" for t in taken) + "."
    if kind == K.GERMAN_LEVEL:
        needed = CEFR.get(str(value), 0)
        if applicant.german == 0:
            return "unknown", f"Needs German at {value}. Add your German level."
        return (
            ("pass", f"Your German meets {value}.")
            if applicant.german >= needed
            else ("fail", f"Needs German at {value}.")
        )
    if kind == K.SUBJECT:
        words = [w.lower() for w in (value if isinstance(value, list) else [value])]
        if any(word in studied for word in words for studied in applicant.fields):
            return "pass", "Your subject matches."
        return "unknown", "The university decides whether your subject is close enough."
    if kind == K.WORK_EXPERIENCE:
        if not applicant.has_work:
            return "unknown", "Add your work history to check this."
        months = int(value)
        return (
            ("pass", f"You have {applicant.months_experience} months.")
            if applicant.months_experience >= months
            else ("fail", f"Needs {months} months; you have {applicant.months_experience}.")
        )
    return "unknown", "Checked by the university."


def admissibility(programme: Programme, applicant: Applicant) -> dict:
    checks, statuses = [], []
    for requirement in programme.entry_requirements.all():
        outcome, detail = _check(requirement, applicant)
        checks.append(
            {"kind": requirement.kind, "requirement": requirement.text, "outcome": outcome, "detail": detail}
        )
        if requirement.kind != Requirement.Kind.OTHER:
            statuses.append(outcome)
    if not statuses:
        # Nothing we can check it against: say so rather than call it a match.
        checks.append(
            {
                "kind": "other",
                "requirement": "Entry requirements",
                "outcome": "unknown",
                "detail": "We don't have this programme's entry requirements yet. Check them with the institution.",
            }
        )
        statuses.append("unknown")
    status = "not_admissible" if "fail" in statuses else "maybe" if "unknown" in statuses else "admissible"
    return {"status": status, "checks": checks}


# ---------------------------------------------------------------------------
# Cost
# ---------------------------------------------------------------------------


def _years(months: int) -> int:
    return max(1, math.ceil(months / 12))


def _ngn(amount: Decimal, currency: str) -> tuple[Decimal | None, dict | None]:
    if currency.upper() == "NGN":
        return amount, None
    try:
        converted = fx.convert(amount, currency)
    except fx.NoRate:
        return None, None
    return converted.converted, converted.as_dict()


def _line(label, amount, currency, total, *, source=None, verified_at=None, stale=False, per="") -> dict:
    ngn, rate = _ngn(total, currency)
    return {
        "label": label,
        "amount": str(amount),
        "currency": currency,
        "per": per,
        "total": str(total),
        "ngn": str(ngn) if ngn is not None else None,
        "rate": rate,
        "source_name": source.name if source else None,
        "source_url": source.url if source else None,
        "verified_at": verified_at.isoformat() if verified_at else None,
        "stale": stale,
    }


def study_route(country: str) -> Route | None:
    return (
        Route.objects.filter(country=country, family=Route.Family.STUDY, is_active=True)
        .order_by("display_order")
        .first()
    )


def cost(programme: Programme, route_costs: list[RouteCost], scholarships: list[Scholarship]) -> dict:
    months = programme.duration_months or 0  # search only shows programmes with one
    years = _years(months)
    lines: list[dict] = []
    proof: list[dict] = []
    missing: list[str] = []
    if programme.tuition_amount is None:
        missing.append("tuition")
    else:
        units = {"year": years, "semester": max(1, math.ceil(months / 6)), "total": 1}[
            programme.tuition_period
        ]
        lines.append(
            _line(
                "Tuition",
                programme.tuition_amount,
                programme.tuition_currency or "EUR",
                programme.tuition_amount * units,
                source=programme.source,
                verified_at=programme.verified_at or programme.updated_at,
                stale=programme.is_stale,
                per=programme.tuition_period,
            )
        )
    categories = {c.category for c in route_costs}
    if RouteCost.Category.LIVING not in categories:
        missing.append("living costs")
    if RouteCost.Category.VISA_FEE not in categories:
        missing.append("visa fee")
    for item in route_costs:
        if item.optional:
            continue
        count = (
            {"once": 1, "year": years, "month": months}[item.per] * item.quantity
            if item.per != "once"
            else item.quantity
        )
        line = _line(
            item.label,
            item.amount,
            item.currency,
            item.amount * count,
            source=item.source,
            verified_at=item.verified_at,
            stale=item.is_stale,
            per=item.per,
        )
        (proof if item.category == RouteCost.Category.PROOF_OF_FUNDS else lines).append(line)

    unconverted = [line["label"] for line in lines + proof if line["ngn"] is None]
    spend = sum((Decimal(line["ngn"]) for line in lines if line["ngn"] is not None), Decimal("0"))
    tuition_ngn = (
        Decimal(lines[0]["ngn"])
        if lines and lines[0]["label"] == "Tuition" and lines[0]["ngn"]
        else Decimal("0")
    )
    automatic, competitive = Decimal("0"), []
    for scholarship in scholarships:
        saving = tuition_ngn if scholarship.covers_full_tuition else None
        if saving is None and scholarship.value_amount is not None:
            saving, _ = _ngn(scholarship.value_amount, scholarship.value_currency or "NGN")
        if saving is None:
            continue
        if scholarship.automatic:
            automatic = max(automatic, saving)
        else:
            competitive.append(
                {"id": str(scholarship.pk), "name": scholarship.name, "could_save_ngn": str(saving)}
            )
    complete = not missing and not unconverted
    return {
        "lines": lines,
        "proof_of_funds": proof,
        "spend_ngn": str(spend),
        "after_scholarships_ngn": str(max(Decimal("0"), spend - automatic)),
        "automatic_scholarship_ngn": str(automatic),
        "competitive_scholarships": competitive,
        "proof_of_funds_ngn": str(
            sum((Decimal(line["ngn"]) for line in proof if line["ngn"] is not None), Decimal("0"))
        ),
        "complete": complete,
        "missing": missing + [f"no exchange rate for {label}" for label in unconverted],
    }


# ---------------------------------------------------------------------------
# Scholarships
# ---------------------------------------------------------------------------


def open_scholarships() -> list[Scholarship]:
    today = timezone.localdate()
    return list(
        Scholarship.objects.select_related("source")
        .filter(is_active=True)
        .filter(Q(deadline__isnull=True) | Q(deadline__gte=today))
        .order_by("-featured", "name")
    )


def eligible_scholarships(
    applicant: Applicant,
    *,
    country: str | None = None,
    level: str | None = None,
    institution_id=None,
    pool: list[Scholarship] | None = None,
) -> list[Scholarship]:
    """``pool`` is :func:`open_scholarships`, loaded once when scoring many programmes."""
    scholarships = open_scholarships() if pool is None else pool
    found = []
    for scholarship in scholarships:
        if country and country not in scholarship.countries:
            continue
        if level and scholarship.levels and level not in scholarship.levels:
            continue
        if scholarship.institution_id and scholarship.institution_id != institution_id:
            continue
        allowed = scholarship.nationalities or ["*"]
        if applicant.nationalities:
            if "*" not in allowed and not applicant.nationalities & set(allowed):
                continue
            if applicant.nationalities <= set(scholarship.excluded_nationalities):
                continue
        found.append(scholarship)
    return found


def scholarship_eligibility(
    scholarship: Scholarship, applicant: Applicant, *, country: str | None = None, level: str | None = None
) -> dict:
    """Same pass/fail/unknown aggregation as :func:`admissibility`, for one
    scholarship viewed on its own (its list entry only filters, it doesn't
    explain — this is what the detail page shows)."""
    checks = []

    if not scholarship.nationalities:
        checks.append({"kind": "nationality", "outcome": "pass", "detail": "Open to any nationality."})
    elif not applicant.nationalities:
        checks.append(
            {
                "kind": "nationality",
                "outcome": "unknown",
                "detail": "Add your nationality to your profile to check this.",
            }
        )
    elif applicant.nationalities & set(scholarship.nationalities) and not (
        applicant.nationalities <= set(scholarship.excluded_nationalities)
    ):
        checks.append({"kind": "nationality", "outcome": "pass", "detail": "Your nationality is eligible."})
    else:
        checks.append({"kind": "nationality", "outcome": "fail", "detail": "Not open to your nationality."})

    if country:
        outcome = "pass" if country in scholarship.countries else "fail"
        detail = f"Covers {country}." if outcome == "pass" else f"Doesn't cover {country}."
        checks.append({"kind": "country", "outcome": outcome, "detail": detail})

    if level:
        outcome = "pass" if not scholarship.levels or level in scholarship.levels else "fail"
        detail = "Open to your study level." if outcome == "pass" else "Not open to your study level."
        checks.append({"kind": "level", "outcome": outcome, "detail": detail})

    today = timezone.localdate()
    if scholarship.deadline is None:
        checks.append({"kind": "deadline", "outcome": "pass", "detail": "No fixed deadline."})
    elif scholarship.deadline >= today:
        checks.append(
            {"kind": "deadline", "outcome": "pass", "detail": f"Apply by {scholarship.deadline.isoformat()}."}
        )
    else:
        checks.append({"kind": "deadline", "outcome": "fail", "detail": "The deadline has passed."})

    statuses = [c["outcome"] for c in checks]
    status = "not_eligible" if "fail" in statuses else "maybe" if "unknown" in statuses else "eligible"
    return {"status": status, "checks": checks}


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def flags(programme: Programme) -> dict:
    school = programme.school
    country = school.country_code
    return {
        "post_study_work": programme.post_study_work,
        "pgwp_eligible": programme.pgwp_eligible if country == "CA" else None,
        "licensed_student_sponsor": school.licensed_student_sponsor if country == "GB" else None,
        "designated_learning_institution": bool(school.dli_number) if country == "CA" else None,
        "shortage_subject": programme.shortage_subject,
    }


def next_intake(programme: Programme) -> Intake | None:
    today = timezone.localdate()
    upcoming = [i for i in programme.study_intakes.all() if (i.deadline or i.starts_on) >= today]
    return upcoming[0] if upcoming else None


def programme_queryset():
    """Every programme study search can show: a study level (not a secondary
    school or language course), a known length, and live at a live school."""
    return (
        Programme.objects.filter(
            is_active=True,
            archived_at__isnull=True,
            school__is_active=True,
            school__archived_at__isnull=True,
            duration_months__isnull=False,
        )
        .exclude(study_level="")
        .select_related("school__country", "source")
        .prefetch_related(
            "entry_requirements",
            Prefetch("study_intakes", queryset=Intake.objects.order_by("starts_on")),
        )
    )


def evaluate(
    programme: Programme,
    applicant: Applicant,
    route_costs: list[RouteCost],
    scholarship_pool: list[Scholarship] | None = None,
) -> dict:
    scholarships = eligible_scholarships(
        applicant,
        country=programme.school.country_code,
        level=programme.study_level,
        institution_id=programme.school_id,
        pool=scholarship_pool,
    )
    intake = next_intake(programme)
    return {
        "admissibility": admissibility(programme, applicant),
        "cost": cost(programme, route_costs, scholarships),
        "flags": flags(programme),
        "next_intake": None
        if intake is None
        else {
            "starts_on": intake.starts_on.isoformat(),
            "deadline": intake.deadline.isoformat() if intake.deadline else None,
            "note": intake.deadline_note,
        },
        "scholarships": [{"id": str(s.pk), "name": s.name, "automatic": s.automatic} for s in scholarships],
    }


def route_costs_for(country: str) -> list[RouteCost]:
    route = study_route(country)
    return list(route.costs.select_related("source")) if route else []


def _scoring_order(sort: str) -> tuple:
    """Which programmes get scored when there are more than ``MAX_SCORED``.

    Sorting by cost, the cheapest tuition goes first, so the top of the list
    really is the cheapest rather than the cheapest of the first names."""
    if sort in ("cost_after_scholarships", "cost"):
        return (F("tuition_amount").asc(nulls_last=True), "name")
    return ("name",)


def search(
    candidate,
    *,
    country: str,
    level: str | None = None,
    query: str = "",
    subject: str = "",
    city: str = "",
    language: str | None = None,
    post_study_work: bool | None = None,
    has_scholarships: bool = False,
    tuition_max: Decimal | None = None,
    intake_within: int | None = None,
    include_not_admissible: bool = False,
    sort: str = "cost_after_scholarships",
) -> dict:
    programmes = programme_queryset().filter(school__country__iso_code=country)
    if level:
        programmes = programmes.filter(study_level=level)
    if language:
        programmes = programmes.filter(language=language)
    if query:
        programmes = programmes.filter(Q(name__icontains=query) | Q(subject__icontains=query))
    if subject:
        programmes = programmes.filter(subject__icontains=subject)
    if city:
        programmes = programmes.filter(school__city__icontains=city)
    if post_study_work is not None:
        programmes = programmes.filter(post_study_work=post_study_work)
    applicant = applicant_for(candidate)
    costs = route_costs_for(country)
    within = timezone.localdate() + timedelta(days=intake_within) if intake_within else None
    results, not_admissible = [], 0
    pool = open_scholarships()
    with fx.cached_rates():
        for programme in programmes.order_by(*_scoring_order(sort))[:MAX_SCORED]:
            evaluated = evaluate(programme, applicant, costs, pool)
            if evaluated["admissibility"]["status"] == "not_admissible":
                not_admissible += 1
                if not include_not_admissible:
                    continue
            if has_scholarships and not evaluated["scholarships"]:
                continue
            if tuition_max is not None and Decimal(evaluated["cost"]["spend_ngn"]) > tuition_max:
                continue
            if within is not None:
                intake = evaluated["next_intake"]
                due = intake and (intake["deadline"] or intake["starts_on"])
                if not due or date.fromisoformat(due) > within:
                    continue
            results.append((programme, evaluated))

    def cost_key(field_name):
        return lambda pair: (not pair[1]["cost"]["complete"], Decimal(pair[1]["cost"][field_name]))

    keys = {
        "cost_after_scholarships": cost_key("after_scholarships_ngn"),
        "cost": cost_key("spend_ngn"),
        "deadline": lambda pair: (
            pair[1]["next_intake"] is None or pair[1]["next_intake"]["deadline"] is None,
            (pair[1]["next_intake"] or {}).get("deadline") or "",
        ),
        "name": lambda pair: pair[0].name.lower(),
    }
    results.sort(key=keys.get(sort, keys["cost_after_scholarships"]))
    return {"results": results, "not_admissible": not_admissible, "applicant": applicant}
