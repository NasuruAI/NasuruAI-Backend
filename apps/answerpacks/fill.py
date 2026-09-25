"""Factual answers straight from the confirmed profile: no model involved (M3-4).

Every answer says where it came from ("Profile: work 2021–2026"). Sensitive
questions are never pre-filled (M3-6): they get guidance instead. When the
profile doesn't hold the answer we say so rather than guess, and a yes/no
question is never answered "No" on the candidate's behalf.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

from apps.candidates.models import DESTINATIONS, ProfileFact
from apps.candidates.services import months_of_experience

from .models import Answer, FormField

C = FormField.Category
K = Answer.Kind

_LEVEL_ORDER: list[str | None] = [
    "secondary",
    "vocational",
    "other",
    "diploma",
    "bachelor",
    "master",
    "doctorate",
]
_CEFR: dict[str | None, int] = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}

GUIDANCE: dict[str, str] = {
    C.SPONSORSHIP: (
        "Answer truthfully. If you will need a visa to work in {country}, answer that you need sponsorship. "
        "Employers who sponsor expect this question, and a wrong answer can cost you the offer or the visa later."
    ),
    C.CRIMINAL: (
        "Answer truthfully and read the exact wording: some questions ask only about unspent convictions. "
        "If you're unsure what counts, get advice before answering."
    ),
    C.SALARY: "Your call. Say what you're looking for; don't go below what the visa requires.{threshold}",
    C.NOTICE: "Give your real notice period, and allow time for the visa: work visas usually take several weeks.",
    C.EQUAL_OPPORTUNITIES: (
        'Optional. You can choose "Decline to self-identify" or leave it blank. It isn\'t used to decide on your application.'
    ),
}


@dataclass
class Profile:
    """Everything a factual answer may read, gathered once per pack."""

    first_name: str = ""
    last_name: str = ""
    email: str = ""
    phone: str = ""
    location: str = ""
    work: list[tuple[str, dict]] = field(default_factory=list)  # (fact id, data), newest first
    education: list[tuple[str, dict]] = field(default_factory=list)  # highest first
    skills: list[tuple[str, str]] = field(default_factory=list)
    languages: list[tuple[str, dict]] = field(default_factory=list)
    has_cv: str = ""
    job_country: str = ""
    salary_threshold: str = ""

    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}".strip()


def _date_key(work: dict) -> str:
    return "9999" if work.get("current") else (work.get("end") or work.get("start") or "")


def build_profile(candidate, job) -> Profile:
    user = candidate.user
    student = getattr(user, "student_profile", None)
    facts = candidate.facts.filter(status=ProfileFact.Status.CONFIRMED)
    by_kind: dict[str, list[tuple[str, dict]]] = {}
    for fact in facts:
        by_kind.setdefault(fact.kind, []).append((str(fact.pk), fact.data))
    work = sorted(by_kind.get("work", []), key=lambda pair: _date_key(pair[1]), reverse=True)
    education = sorted(
        by_kind.get("education", []),
        key=lambda pair: (
            _LEVEL_ORDER.index(pair[1].get("level")) if pair[1].get("level") in _LEVEL_ORDER else 0
        ),
        reverse=True,
    )
    location = ", ".join(
        part
        for part in [getattr(student, "state_of_residence", ""), getattr(student, "country_of_residence", "")]
        if part
    )
    cv = candidate.documents.filter(kind="cv").order_by("-created_at").first()
    return Profile(
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        phone=user.phone or getattr(student, "whatsapp", ""),
        location=location,
        work=work,
        education=education,
        skills=[(fid, data["name"]) for fid, data in by_kind.get("skill", [])],
        languages=by_kind.get("language", []),
        has_cv=cv.original_filename if cv else "",
        job_country=job.country,
        salary_threshold=_threshold(job.country),
    )


def _threshold(country: str) -> str:
    from apps.jobs import checks as job_checks
    from apps.rules.models import RuleVersion

    spec = job_checks.SALARY_RULES.get(country)
    if spec is None:
        return ""
    rule = (
        RuleVersion.objects.filter(
            route__code=spec[0], group=spec[1], key="salary_general", status=RuleVersion.Status.PUBLISHED
        )
        .order_by("-effective_from")
        .first()
    )
    if rule is None or not isinstance(rule.value, (int, float)):
        return ""
    return f" The general visa salary threshold is {rule.value:,.0f} {rule.unit} a year."


# ---------------------------------------------------------------------------
# Answering
# ---------------------------------------------------------------------------


def _answer(kind: str, value: str | None = "", source: str = "", fact_ids=(), guidance: str = "") -> dict:
    return {
        "kind": kind,
        "value": value or "",
        "source": source,
        "fact_ids": list(fact_ids),
        "guidance": guidance,
    }


def _missing(what: str) -> dict:
    return _answer(K.MISSING, guidance=f"{what} isn't in your profile. Add it once and it's used everywhere.")


def _years(work: dict) -> str:
    start = (work.get("start") or "")[:4]
    end = "now" if work.get("current") else (work.get("end") or "")[:4]
    return f"{start}–{end}" if start else ""


def _personal(item: FormField, text: str, profile: Profile) -> dict:
    if re.search(r"first|given|preferred", text):
        value = profile.first_name
    elif re.search(r"last|surname|family", text):
        value = profile.last_name
    else:
        value = profile.full_name
    return _answer(K.FILLED, value, "Account") if value else _missing("Your name")


def _contact(item: FormField, text: str, profile: Profile) -> dict:
    if "mail" in text:
        # Accounts made with a phone number may have no email yet.
        return (
            _answer(K.FILLED, profile.email, "Account") if profile.email else _missing("Your email address")
        )
    if re.search(r"phone|mobile", text):
        return _answer(K.FILLED, profile.phone, "Account") if profile.phone else _missing("Your phone number")
    if re.search(r"city|location|address|country|based|located", text):
        return (
            _answer(K.FILLED, profile.location, "Account") if profile.location else _missing("Where you live")
        )
    return _missing("This link")


def _work(item: FormField, text: str, profile: Profile) -> dict:
    if "experience" in text:
        months = months_of_experience([data for _, data in profile.work])
        if not months:
            return _missing("Your work history")
        ids = [fid for fid, _ in profile.work]
        return _answer(
            K.FILLED, str(months // 12), f"Profile: {len(profile.work)} roles, {months // 12} years", ids
        )
    if not profile.work:
        return _missing("Your work history")
    fact_id, latest = profile.work[0]
    source = f"Profile: {latest['title']} at {latest['employer']} {_years(latest)}".strip()
    if re.search(r"company|employer|organi[sz]ation|\borg\b", text):
        return _answer(K.FILLED, latest["employer"], source, [fact_id])
    return _answer(K.FILLED, latest["title"], source, [fact_id])


def _education(item: FormField, text: str, profile: Profile) -> dict:
    if not profile.education:
        return _missing("Your education")
    fact_id, top = profile.education[0]
    source = f"Profile: {top['qualification']}, {top['institution']}"
    if re.search(r"school|university|college|institution", text):
        return _answer(K.FILLED, top["institution"], source, [fact_id])
    if re.search(r"field|major|subject|discipline", text) and top.get("field"):
        return _answer(K.FILLED, top["field"], source, [fact_id])
    if re.search(r"grade|gpa|class", text) and top.get("grade"):
        return _answer(K.FILLED, top["grade"], source, [fact_id])
    return _answer(K.FILLED, top["qualification"], source, [fact_id])


def _eligibility(item: FormField, text: str, profile: Profile) -> dict:
    """Yes only when the profile shows it; otherwise the candidate answers."""
    for fact_id, skill in profile.skills:
        if len(skill) > 1 and re.search(rf"(?<![\w+#]){re.escape(skill.lower())}(?![\w+#])", text):
            return _answer(K.FILLED, "Yes", f"Profile: skills ({skill})", [fact_id])
    for fact_id, lang in profile.languages:
        name = lang.get("language", "").lower()
        if (
            name
            and re.search(rf"\b{re.escape(name)}\b", text)
            and _CEFR.get(lang.get("level"), 0) >= _CEFR["B2"]
        ):
            return _answer(K.FILLED, "Yes", f"Profile: {lang['language']} {lang['level']}", [fact_id])
    return _answer(K.YOU_ANSWER, guidance="Answer this yourself: your profile doesn't show it either way.")


def _fit_options(item: FormField, answer: dict) -> dict:
    """A choice field needs one of its own options, never free text."""
    if answer["kind"] != K.FILLED or not item.options:
        return answer
    value = answer["value"].strip().lower()
    labels = [option["label"] for option in item.options]
    match = next((label for label in labels if label.strip().lower() == value), None) or next(
        (label for label in labels if value and (value in label.lower() or label.lower() in value)), None
    )
    if match is None:
        return _answer(
            K.YOU_ANSWER, guidance=f"Pick the option closest to: {answer['value']} ({answer['source']})."
        )
    return {**answer, "value": match}


def answer(item: FormField, profile: Profile) -> dict | None:
    """The factual answer, or ``None`` for a written (free-text) answer."""
    text = f"{item.label} {item.key.replace('_', ' ')}".lower()
    category = item.category
    if category in FormField.SENSITIVE:
        country = DESTINATIONS.get(profile.job_country, "this country")
        guidance = GUIDANCE[category].format(country=country, threshold=profile.salary_threshold)
        return _answer(K.YOU_ANSWER, guidance=guidance)
    if category == C.FREE_TEXT:
        return None
    if category == C.FILE_UPLOAD:
        what = "cover letter" if "cover" in text else "CV"
        if what == "CV" and profile.has_cv:
            return _answer(
                K.UPLOAD,
                source=f"Documents: {profile.has_cv}",
                guidance="Upload your CV. A tailored version for this job can be made from your profile.",
            )
        return _answer(
            K.UPLOAD,
            guidance=f"Upload your {what}. We can make one in this country's format from your profile.",
        )
    handlers: dict[str, Callable] = {
        C.PERSONAL: _personal,
        C.CONTACT: _contact,
        C.WORK_HISTORY: _work,
        C.EDUCATION: _education,
        C.ELIGIBILITY: _eligibility,
        C.SKILLS: _eligibility,
    }
    handler = handlers.get(category)
    if handler is None:
        return _answer(K.YOU_ANSWER, guidance="We can't answer this one from your profile.")
    return _fit_options(item, handler(item, text, profile))
