"""Verification: five checks, each from real data, each with its evidence (PRD M2-3).

Scoring is deliberately simple and published (principles A4, A6):

=================  ======  ==========================================
Check              Points  Source
=================  ======  ==========================================
company_real       25      Company registry (Companies House for GB)
can_sponsor        30      Official sponsor registers; Germany needs none
on_employer_site   20      The employer's own ATS board, or its domain
salary_threshold   10      The published visa rule for the country
scam_flags         15      Red flags in the posting's own words
=================  ======  ==========================================

A pass earns full points, *unknown* half, a fail none. Scam flags cap the
score at 20, and a dissolved company caps it at 30, whatever else passed.
Bands: 80+ high, 60+ verified (shown), 40+ caution (behind a toggle), below
40 never shown (business rule BR5).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

from django.db.models import Q
from django.utils import timezone

from apps.rules.models import Route, RuleVersion

from .models import Employer, Job, JobCheck, SponsorRegisterEntry
from .normalize import same_organisation

Outcome = JobCheck.Outcome
Check = JobCheck.Check

WEIGHTS: dict[str, int] = {
    Check.COMPANY_REAL: 25,
    Check.CAN_SPONSOR: 30,
    Check.ON_EMPLOYER_SITE: 20,
    Check.SALARY_THRESHOLD: 10,
    Check.SCAM_FLAGS: 15,
}
SCAM_CAP = 20
DISSOLVED_CAP = 30
VISIBLE_AT = 60

#: The work route and salary rule each country's jobs are checked against.
SALARY_RULES = {
    "GB": ("gb-skilled-worker", "salary"),
    "DE": ("de-blue-card", "salary"),
}
#: Countries where no sponsor licence exists: any employer can hire through
#: the national work routes (Germany: Blue Card and skilled-worker visas).
NO_LICENCE_NEEDED = {
    "DE": "Germany has no sponsor licence: any employer can hire through the Blue Card or a skilled-worker visa."
}
ATS_PROVIDERS = {"greenhouse", "lever", "ashby"}

#: Money asked of the candidate. Each match is kept only if the employer is
#: not the one paying ("we cover your visa fee" is a benefit, not a scam).
FEE_PATTERNS = [
    re.compile(
        r"\b(application|processing|registration|visa|training|placement|onboarding|medical|cos|"
        r"certificate of sponsorship|sponsorship|refundable)\s+(fee|charge|deposit)s?\b",
        re.I,
    ),
    re.compile(
        r"\b(pay|send|transfer|deposit)\b[^.\n]{0,40}?\b(fees?|charges?|deposit|cos|certificate of sponsorship|"
        r"visa|processing|flight|ticket|medical|money)\b",
        re.I,
    ),
    re.compile(r"(₦|ngn|naira|\$|£|€)\s?\d[\d,.]*[^.\n]{0,40}?\b(fee|deposit|charge)s?\b", re.I),
]
_EMPLOYER_PAYS_BEFORE = re.compile(
    r"\b(we|us|company|employer|sponsor|organi[sz]ation)\b(?:(?!\byou\b)[^.\n]){0,30}"
    r"\b(cover|pay|reimburse|bear|meet|fund|refund)\w*\b(?:(?!\byou\b)[^.\n])*$",
    re.I,
)
_PAID_BY_EMPLOYER = r"\b(covered|paid|reimbursed|borne|funded)\s+by\s+(us|the\s+(company|employer))\b"
_EMPLOYER_PAYS_AFTER = re.compile(r"^[^.\n]{0,15}" + _PAID_BY_EMPLOYER, re.I)
# "Relocation costs are covered by the company, including the visa fee."
_EMPLOYER_PAID_EARLIER = re.compile(_PAID_BY_EMPLOYER + r"[^.\n]*$", re.I)
OTHER_PATTERNS = [
    (
        re.compile(
            r"\b(visa\s+guaranteed|guaranteed\s+visa|100%\s+visa|visa\s+approval\s+guaranteed|guaranteed\s+(job|approval))\b",
            re.I,
        ),
        "promises a visa",
    ),
    (
        re.compile(r"[\w.+-]+@(gmail|yahoo|hotmail|outlook)\.com\b", re.I),
        "uses a free email address for applications",
    ),
    (re.compile(r"\b(whats\s?app|telegram)\b", re.I), "moves contact to WhatsApp or Telegram"),
]


def _employer_pays(text: str, start: int, end: int) -> bool:
    before = text[max(0, start - 60) : end]
    return bool(
        _EMPLOYER_PAYS_BEFORE.search(before)
        or _EMPLOYER_PAID_EARLIER.search(text[max(0, start - 80) : start])
        or _EMPLOYER_PAYS_AFTER.search(text[end : end + 40])
    )


def fee_requests(text: str) -> list[str]:
    """The words asking the candidate for money, if any."""
    found = []
    for pattern in FEE_PATTERNS:
        for match in pattern.finditer(text):
            if not _employer_pays(text, match.start(), match.end()):
                found.append(" ".join(match.group(0).split())[:200])
    return list(dict.fromkeys(found))


def red_flags(text: str) -> list[str]:
    flags = ["asks for a fee"] if fee_requests(text) else []
    return flags + [label for pattern, label in OTHER_PATTERNS if pattern.search(text)]


@dataclass
class Result:
    check: str
    outcome: str
    evidence: str
    source_url: str = ""

    @property
    def points(self) -> int:
        weight = WEIGHTS[self.check]
        points: dict[str, int] = {Outcome.PASS: weight, Outcome.UNKNOWN: weight // 2, Outcome.FAIL: 0}
        return points[self.outcome]


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _register_match(employer: Employer, register: str) -> SponsorRegisterEntry | None:
    return (
        SponsorRegisterEntry.objects.select_related("source")
        .filter(register=register, normalized_name=employer.normalized_name)
        .first()
    )


def check_company(job: Job) -> Result:
    employer = job.employer
    if employer.registry_status == Employer.RegistryStatus.ACTIVE:
        number = f" {employer.registry_number}" if employer.registry_number else ""
        return Result(
            Check.COMPANY_REAL,
            Outcome.PASS,
            f"Active on the company register{number} ({employer.registry_name}).",
        )
    if employer.registry_status == Employer.RegistryStatus.INACTIVE:
        return Result(
            Check.COMPANY_REAL,
            Outcome.FAIL,
            "The company register shows this company as dissolved or inactive.",
        )
    register = SponsorRegisterEntry.FOR_COUNTRY.get(job.country)
    entry = _register_match(employer, register) if register else None
    if entry is not None:
        return Result(
            Check.COMPANY_REAL,
            Outcome.PASS,
            f"Listed on the {entry.get_register_display()}.",
            entry.source.url,
        )
    return Result(
        Check.COMPANY_REAL, Outcome.UNKNOWN, "We haven't confirmed this company on an official register yet."
    )


def check_sponsor(job: Job) -> Result:
    if job.country in NO_LICENCE_NEEDED:
        return Result(Check.CAN_SPONSOR, Outcome.PASS, NO_LICENCE_NEEDED[job.country])
    register = SponsorRegisterEntry.FOR_COUNTRY.get(job.country)
    if register is None:
        return Result(
            Check.CAN_SPONSOR,
            Outcome.UNKNOWN,
            "There is no public sponsor register for this country; ask the employer.",
        )
    loaded = SponsorRegisterEntry.objects.filter(register=register).select_related("source").first()
    if loaded is None:
        return Result(
            Check.CAN_SPONSOR, Outcome.UNKNOWN, "The official sponsor register hasn't been imported yet."
        )
    if loaded.is_stale:
        return Result(
            Check.CAN_SPONSOR,
            Outcome.UNKNOWN,
            "Our copy of the sponsor register is awaiting a refresh.",
            loaded.source.url,
        )
    entry = _register_match(job.employer, register)
    if entry is None:
        return Result(
            Check.CAN_SPONSOR,
            Outcome.FAIL,
            f"Not found on the {loaded.get_register_display()} (checked {loaded.verified_at:%d %b %Y}).",
            loaded.source.url,
        )
    if (
        register == SponsorRegisterEntry.Register.UK_WORKERS
        and entry.routes
        and not any("skilled worker" in route.lower() for route in entry.routes)
    ):
        return Result(
            Check.CAN_SPONSOR,
            Outcome.UNKNOWN,
            f"Licensed for {', '.join(entry.routes)}, not the Skilled Worker route; ask the employer.",
            entry.source.url,
        )
    rating = f", {entry.rating}" if entry.rating else ""
    return Result(
        Check.CAN_SPONSOR,
        Outcome.PASS,
        f"On the {entry.get_register_display()}{rating} (checked {entry.verified_at:%d %b %Y}).",
        entry.source.url,
    )


def check_employer_site(job: Job) -> Result:
    providers = set(job.sources.values_list("posting__feed__provider", flat=True))
    if providers & ATS_PROVIDERS:
        board = sorted(providers & ATS_PROVIDERS)[0].capitalize()
        return Result(
            Check.ON_EMPLOYER_SITE, Outcome.PASS, f"Posted on the employer's own {board} careers board."
        )
    if job.employer.domain and same_organisation(job.apply_domain, job.employer.domain):
        return Result(
            Check.ON_EMPLOYER_SITE,
            Outcome.PASS,
            f"The apply link goes to the employer's own site ({job.apply_domain}).",
        )
    if job.employer.domain and job.apply_domain:
        return Result(
            Check.ON_EMPLOYER_SITE,
            Outcome.FAIL,
            f"The apply link goes to {job.apply_domain}, not the employer's site ({job.employer.domain}).",
        )
    return Result(
        Check.ON_EMPLOYER_SITE,
        Outcome.UNKNOWN,
        "We couldn't match this posting to the employer's own site yet.",
    )


def _annual(job: Job) -> Decimal | None:
    if job.salary_min is None or job.salary_is_estimate:
        return None
    multiplier = {"year": 1, "": 1, "month": 12}.get(job.salary_period)
    return None if multiplier is None else job.salary_min * multiplier


def check_salary(job: Job) -> Result:
    spec = SALARY_RULES.get(job.country)
    if spec is None:
        return Result(
            Check.SALARY_THRESHOLD, Outcome.UNKNOWN, "No salary threshold is tracked for this country yet."
        )
    route_code, group = spec
    today = timezone.localdate()
    rules = list(
        RuleVersion.objects.select_related("source")
        .filter(
            route__code=route_code,
            group=group,
            status=RuleVersion.Status.PUBLISHED,
            effective_from__lte=today,
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=today))
    )
    values = sorted(
        (Decimal(str(rule.value)), rule) for rule in rules if isinstance(rule.value, (int, float))
    )
    if not values:
        return Result(
            Check.SALARY_THRESHOLD, Outcome.UNKNOWN, "The visa salary threshold isn't recorded yet."
        )
    salary = _annual(job)
    if salary is None:
        reason = (
            "the salary shown is the job board's estimate"
            if job.salary_is_estimate
            else "the posting doesn't state a salary"
        )
        return Result(Check.SALARY_THRESHOLD, Outcome.UNKNOWN, f"We can't compare: {reason}.")
    general, general_rule = values[-1]
    lowest, lowest_rule = values[0]
    currency = general_rule.unit
    if job.salary_currency and currency and job.salary_currency != currency:
        return Result(
            Check.SALARY_THRESHOLD,
            Outcome.UNKNOWN,
            f"The salary is in {job.salary_currency}, the threshold in {currency}.",
        )
    route = Route.objects.filter(code=route_code).first()
    name = route.name if route else route_code
    if salary >= general:
        return Result(
            Check.SALARY_THRESHOLD,
            Outcome.PASS,
            f"{salary:,.0f} {currency} meets the {name} threshold of {general:,.0f}.",
            general_rule.source.url,
        )
    if salary >= lowest:
        return Result(
            Check.SALARY_THRESHOLD,
            Outcome.UNKNOWN,
            f"{salary:,.0f} {currency} is below the general threshold ({general:,.0f}) but meets a lower rate "
            f"({lowest:,.0f}) that applies only in some cases.",
            lowest_rule.source.url,
        )
    return Result(
        Check.SALARY_THRESHOLD,
        Outcome.FAIL,
        f"{salary:,.0f} {currency} is below the {name} threshold of {general:,.0f}.",
        general_rule.source.url,
    )


def check_scam(job: Job) -> Result:
    text = f"{job.title}\n{job.description_text}"
    flags = red_flags(text)
    if job.employer.is_blocked:
        flags.insert(0, "the employer is on our confirmed-scam list")
    if flags:
        return Result(Check.SCAM_FLAGS, Outcome.FAIL, "Red flags: " + "; ".join(flags) + ".")
    return Result(
        Check.SCAM_FLAGS,
        Outcome.PASS,
        "No fee requests, visa promises or off-platform contact in the posting.",
    )


CHECKS = (check_company, check_sponsor, check_employer_site, check_salary, check_scam)


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def score(results: list[Result]) -> int:
    total = sum(result.points for result in results)
    by_check = {result.check: result for result in results}
    if by_check.get(Check.SCAM_FLAGS) and by_check[Check.SCAM_FLAGS].outcome == Outcome.FAIL:
        total = min(total, SCAM_CAP)
    if by_check.get(Check.COMPANY_REAL) and by_check[Check.COMPANY_REAL].outcome == Outcome.FAIL:
        total = min(total, DISSOLVED_CAP)
    return total


def band(total: int) -> str:
    if total >= 80:
        return Job.Band.HIGH
    if total >= VISIBLE_AT:
        return Job.Band.VERIFIED
    if total >= 40:
        return Job.Band.CAUTION
    return Job.Band.HIDDEN
