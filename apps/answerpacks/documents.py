"""CVs and cover letters in each destination's format (M3-8, US-303).

What goes on the page comes from confirmed facts, copied, never rewritten:
roles, employers, dates, duties, qualifications, skills. Tailoring to a job
only *orders* things (the duties and skills the posting mentions come first).
The one written part of a CV is a short profile at the top, and of a cover
letter its body; both go through the same grounding checks as written answers
(:mod:`.write`).

Formats:

=====  ==============  =====  ======  ==================================================
Code   Title           Pages  Paper   Notes
=====  ==============  =====  ======  ==================================================
GB/IE  CV              2      A4      No photo, date of birth or nationality
US     Résumé          1      Letter  No photo, date of birth or nationality
CA     Résumé          2      Letter  No photo, date of birth or nationality
DE     Lebenslauf      2      A4      Tabular, German headings, place and date line;
                                      date of birth and nationality only if asked for
NL/CH  CV              2      A4      Personal details only if asked for
=====  ==============  =====  ======  ==================================================

No format includes a photo: none is ever required, and leaving it out is the
safe default everywhere (US-303: "photo optional, off by default").
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field

from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.candidates.models import DESTINATIONS, ProfileFact
from apps.core import llm

from . import translate, write

EN = {
    "profile": "Profile",
    "experience": "Experience",
    "education": "Education",
    "skills": "Skills",
    "certifications": "Certifications",
    "languages": "Languages",
    "personal": "Personal details",
    "present": "Present",
    "birth": "Date of birth",
    "nationality": "Nationality",
}
DE = {
    "profile": "Kurzprofil",
    "experience": "Berufserfahrung",
    "education": "Ausbildung",
    "skills": "Kenntnisse",
    "certifications": "Zertifikate",
    "languages": "Sprachen",
    "personal": "Persönliche Daten",
    "present": "heute",
    "birth": "Geburtsdatum",
    "nationality": "Staatsangehörigkeit",
}
_MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

#: A cover letter's fixed scaffolding (salutation, subject prefix, sign-off) in
#: each supported language. The body itself is written by the model in-language.
_LETTER_SCAFFOLD = {
    "German": {
        "subject": "Bewerbung: ",
        "salutation": "Sehr geehrte Damen und Herren,",
        "closing": "Mit freundlichen Grüßen,",
    },
    "Dutch": {
        "subject": "Sollicitatie: ",
        "salutation": "Geachte heer/mevrouw,",
        "closing": "Met vriendelijke groet,",
    },
}


@dataclass(frozen=True)
class Format:
    code: str
    title: str
    pages: int
    paper: str  # "A4" or "letter"
    headings: dict = field(default_factory=lambda: EN)
    tabular: bool = False
    personal_details_allowed: bool = False
    place_and_date: bool = False
    numeric_dates: bool = False
    #: The destination's own language, when the body can be written in it
    #: (German, Dutch). Empty for English-language formats (GB/IE/US/CA).
    language: str = ""
    #: For the country rules panel (web.md §9): "Germany: photo optional (off)…".
    rules: list[str] = field(default_factory=list)


#: The CV's reorderable sections, left to right in the editor, top to bottom on the page.
SECTION_KEYS: tuple[str, ...] = (
    "summary",
    "experience",
    "education",
    "skills",
    "certifications",
    "languages",
)


FORMATS = {
    "GB": Format("gb", "CV", 2, "A4", rules=["No photo", "No date of birth or nationality"]),
    "IE": Format("ie", "CV", 2, "A4", rules=["No photo", "No date of birth or nationality"]),
    "US": Format(
        "us",
        "Résumé",
        1,
        "letter",
        rules=["No photo", "No date of birth, nationality or marital status", "Usually one page"],
    ),
    "CA": Format("ca", "Résumé", 2, "letter", rules=["No photo", "No date of birth or nationality"]),
    "DE": Format(
        "de",
        "Lebenslauf",
        2,
        "A4",
        DE,
        tabular=True,
        personal_details_allowed=True,
        place_and_date=True,
        numeric_dates=True,
        language="German",
        rules=[
            "Photo optional (off by default)",
            "Date of birth optional",
            "Nationality optional",
            "Signature line optional",
        ],
    ),
    "NL": Format(
        "nl",
        "CV",
        2,
        "A4",
        personal_details_allowed=True,
        language="Dutch",
        rules=["Photo optional (off by default)", "Date of birth and nationality optional"],
    ),
    "CH": Format(
        "ch",
        "CV",
        2,
        "A4",
        personal_details_allowed=True,
        numeric_dates=True,
        language="German",
        rules=["Photo optional (off by default)", "Date of birth and nationality optional"],
    ),
}


def format_for(country: str) -> Format:
    return FORMATS.get(country, FORMATS["GB"])


def _date(value: str | None, fmt: Format) -> str:
    if not value:
        return ""
    year, _, month = value.partition("-")
    if not month:
        return year
    return f"{month}/{year}" if fmt.numeric_dates else f"{_MONTHS[int(month) - 1]} {year}"


def _span(item: dict, fmt: Format) -> str:
    start = _date(item.get("start"), fmt)
    end = fmt.headings["present"] if item.get("current") else _date(item.get("end"), fmt)
    return f"{start} – {end}" if start and end else start or end


def _keywords(job) -> set[str]:
    if job is None:
        return set()
    return set(re.findall(r"[a-z][a-z+#.]{2,}", f"{job.title} {job.description_text}".lower()))


def _relevance(text: str, keywords: set[str]) -> int:
    return len(set(re.findall(r"[a-z][a-z+#.]{2,}", text.lower())) & keywords)


def _order(items: list[str], keywords: set[str]) -> list[str]:
    """The ones the job mentions first; otherwise the candidate's own order."""
    return sorted(items, key=lambda item: -_relevance(item, keywords))


def _confirmed(candidate) -> dict[str, list[tuple[str, dict]]]:
    by_kind: dict[str, list[tuple[str, dict]]] = {}
    for fact in candidate.facts.filter(status=ProfileFact.Status.CONFIRMED).order_by("created_at"):
        by_kind.setdefault(fact.kind, []).append((str(fact.pk), fact.data))
    return by_kind


def _header(candidate) -> dict:
    user = candidate.user
    student = getattr(user, "student_profile", None)
    location = ", ".join(
        p
        for p in [getattr(student, "state_of_residence", ""), getattr(student, "country_of_residence", "")]
        if p
    )
    return {
        "name": f"{user.first_name} {user.last_name}".strip() or user.get_short_name(),
        "contact": [
            part for part in [user.email, user.phone or getattr(student, "whatsapp", ""), location] if part
        ],
        "town": getattr(student, "state_of_residence", "") or getattr(student, "country_of_residence", ""),
    }


def _personal(candidate, fmt: Format, include: bool) -> list[list[str]]:
    if not (include and fmt.personal_details_allowed):
        return []
    questionnaire = candidate_services.get_questionnaire(candidate)
    rows = []
    if questionnaire.date_of_birth:
        born = questionnaire.date_of_birth
        rows.append([fmt.headings["birth"], born.strftime("%d.%m.%Y" if fmt.numeric_dates else "%d %B %Y")])
    if questionnaire.nationality:
        rows.append([fmt.headings["nationality"], questionnaire.nationality])
    return rows


def cv_content(
    candidate,
    job,
    fmt: Format,
    *,
    include_personal_details: bool,
    in_local_language: bool = False,
    subject: str = "",
) -> dict:
    # The body is the candidate's own facts; "in the local language" is a
    # translation of them (and a summary written in that language), never a
    # rewrite. English-language formats have no `language`, so it's a no-op.
    local = in_local_language and bool(fmt.language)
    facts = _confirmed(candidate)
    keywords = _keywords(job)

    def newest(pair):
        data = pair[1]
        return "9999" if data.get("current") else (data.get("end") or data.get("start") or "")

    experience = []
    for _, data in sorted(facts.get("work", []), key=newest, reverse=True):
        place = ", ".join(
            p
            for p in [
                data.get("city") or "",
                DESTINATIONS.get(data.get("country") or "", data.get("country") or ""),
            ]
            if p
        )
        # Ordered by relevance to the job first; every duty is kept and shown
        # (never dropped without saying so — the editor can exclude one, and
        # a page-count fit only hides a bullet, it never deletes it).
        bullets = [
            {"id": uuid.uuid4().hex[:8], "text": duty, "included": True}
            for duty in _order([d for d in data.get("duties", []) if d.strip()], keywords)
        ]
        experience.append(
            {
                "title": data["title"],
                "employer": data["employer"],
                "place": place,
                "dates": _span(data, fmt),
                "bullets": bullets,
            }
        )
    education = [
        {
            "qualification": data["qualification"],
            "institution": data["institution"],
            "dates": _span(data, fmt),
            "detail": data.get("grade") or "",
        }
        for _, data in sorted(facts.get("education", []), key=newest, reverse=True)
    ]
    skills = [data["name"] for _, data in facts.get("skill", [])]
    for _, data in facts.get("work", []):
        skills += data.get("skills", [])
    skills = _order(list(dict.fromkeys(s.strip() for s in skills if s.strip())), keywords)
    certifications = [
        " · ".join(p for p in [data["name"], data.get("issuer") or "", _date(data.get("issued"), fmt)] if p)
        for _, data in facts.get("certification", [])
    ]
    languages = [
        f"{data['language']} ({'native' if data['level'] == 'native' else data['level']})"
        for _, data in facts.get("language", [])
    ]

    summary, summary_flagged, guidance = "", False, ""
    writer_facts = [
        {"id": fid, "kind": kind, **data}
        for kind in ("work", "education", "certification", "skill", "language")
        for fid, data in facts.get(kind, [])
    ]
    if writer_facts and llm.is_enabled():
        task = (
            (
                "Write a 2 to 3 sentence professional profile for the top of the candidate's CV, in the first person "
                "without 'I' (CV style), tailored to this job."
            )
            if job
            else (
                "Write a 2 to 3 sentence professional profile for the top of the candidate's CV, in the first person "
                "without 'I' (CV style)."
            )
        )
        try:
            result = write.grounded(
                task,
                450,
                writer_facts,
                job,
                purpose="answerpacks.cv_profile",
                subject=subject,
                language=fmt.language if local else "",
            )
        except llm.LlmPermanentError:
            result = None  # the profile is optional; the rest of the CV is facts
        if result is not None:
            summary, summary_flagged, guidance = result.text, result.flagged, result.guidance

    today = timezone.localdate()
    header = _header(candidate)
    content = {
        "kind": "cv",
        "format": fmt.code,
        "title": fmt.title,
        "headings": fmt.headings,
        "tabular": fmt.tabular,
        **header,
        "personal": _personal(candidate, fmt, include_personal_details),
        "summary": summary,
        "flagged": summary_flagged,
        "guidance": guidance,
        "experience": experience,
        "education": education,
        "skills": skills,
        "certifications": certifications,
        "languages": languages,
        "place_and_date": ", ".join(p for p in [header["town"], f"{today:%d.%m.%Y}"] if p)
        if fmt.place_and_date
        else "",
        "section_order": list(SECTION_KEYS),
    }
    # The summary is already written in the local language; this translates the
    # copied-across facts (roles, duties, skills, qualifications).
    return _translate_cv(content, fmt.language, subject=subject) if local else content


def _translate_cv(content: dict, language: str, *, subject: str) -> dict:
    """Translate a CV's body into ``language`` in place and return it. Role
    descriptions, duties, skills and qualifications are translated; proper nouns
    (name, employers, institutions, places) are left exactly as they are."""
    slots: list[tuple] = []  # (container, key) pointing at each translatable string
    strings: list[str] = []

    def take(container, key):
        value = container[key]
        if isinstance(value, str) and value.strip():
            slots.append((container, key))
            strings.append(value)

    for role in content["experience"]:
        take(role, "title")
        for bullet in role["bullets"]:
            take(bullet, "text")
    for item in content["education"]:
        take(item, "qualification")
        take(item, "detail")
    for key in ("skills", "certifications", "languages"):
        for index in range(len(content[key])):
            take(content[key], index)

    translated = translate.translate_strings(strings, language, subject=subject)
    for (container, key), value in zip(slots, translated, strict=True):
        container[key] = value
    return content


def letter_content(
    candidate, job, fmt: Format, *, in_local_language: bool = False, subject: str = ""
) -> dict | None:
    """A one-page cover letter for ``job``. ``None`` when there is nothing to write from."""
    local = in_local_language and bool(fmt.language)
    facts = _confirmed(candidate)
    writer_facts = [
        {"id": fid, "kind": kind, **data}
        for kind in ("work", "education", "certification", "skill", "language")
        for fid, data in facts.get(kind, [])
    ]
    if not writer_facts:
        return None
    task = (
        "Write the body of a cover letter for this job: three or four short paragraphs separated by blank lines. "
        "No greeting, no sign-off, no address block: those are added for you. Say why this role, what the candidate "
        "brings (only from the facts), and close with availability to talk."
    )
    result = write.grounded(
        task,
        2400,
        writer_facts,
        job,
        purpose="answerpacks.cover_letter",
        subject=subject,
        language=fmt.language if local else "",
    )
    if result is None:
        return None
    header = _header(candidate)
    subject_line = f"Application: {job.title}"
    salutation = "Dear Hiring Manager,"
    closing = "Yours sincerely," if fmt.code in ("gb", "ie") else "Kind regards,"
    date = timezone.localdate().strftime("%d %B %Y")
    if local:
        scaffold = _LETTER_SCAFFOLD[fmt.language]
        subject_line = f"{scaffold['subject']}{job.title}"
        salutation = scaffold["salutation"]
        closing = scaffold["closing"]
        date = timezone.localdate().strftime("%d.%m.%Y")
    return {
        "kind": "cover_letter",
        "format": fmt.code,
        **header,
        "date": date,
        "recipient": job.employer.name,
        "subject": subject_line,
        "salutation": salutation,
        "paragraphs": [p.strip() for p in result.text.split("\n\n") if p.strip()],
        "closing": closing,
        "flagged": result.flagged,
        "guidance": result.guidance,
    }


# ---------------------------------------------------------------------------
# Statements of purpose: one study programme, its country's convention.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StatementStyle:
    title: str
    #: Its title in the destination's language, when the body can be written in it.
    local_title: str
    limit: int  # characters, including spaces
    pages: int
    salutation: str
    closing: str
    convention: str


_ENGLISH_LETTER = "Dear Admissions Committee,"

#: How admissions offices in each destination expect the statement to read.
STATEMENT_STYLES = {
    "GB": StatementStyle(
        "Personal statement",
        "",
        4000,
        1,
        _ENGLISH_LETTER,
        "Yours faithfully,",
        "UK convention: a personal statement of about 500-650 words. Lead with genuine academic interest in "
        "the subject, show readiness for the course through study and experience, and end with what the "
        "candidate wants to do with the qualification.",
    ),
    "IE": StatementStyle(
        "Personal statement",
        "",
        4000,
        1,
        _ENGLISH_LETTER,
        "Yours faithfully,",
        "Irish convention: a personal statement of about 500-650 words on academic interest, preparation "
        "for the course and goals after it.",
    ),
    "US": StatementStyle(
        "Statement of purpose",
        "",
        5500,
        2,
        _ENGLISH_LETTER,
        "Sincerely,",
        "US convention: a statement of purpose of about 700-900 words. Academic and professional "
        "preparation, the specific interests the candidate wants to pursue, why this programme fits, and "
        "concrete career goals.",
    ),
    "CA": StatementStyle(
        "Statement of purpose",
        "",
        5000,
        2,
        _ENGLISH_LETTER,
        "Sincerely,",
        "Canadian convention: a statement of purpose of about 600-800 words: preparation, why this programme "
        "and institution, and career goals. Canadian study-permit officers also read it, so be clear that "
        "the plan is study first and say how the qualification fits the candidate's career path.",
    ),
    "DE": StatementStyle(
        "Motivation letter",
        "Motivationsschreiben",
        3000,
        1,
        _ENGLISH_LETTER,
        "Kind regards,",
        "German convention: a one-page Motivationsschreiben of about 350-450 words in formal, factual "
        "letter style. Why this programme at this university, which qualifications and experience prepare "
        "the candidate for it, and the goal after graduating. No flowery language.",
    ),
    "NL": StatementStyle(
        "Motivation letter",
        "Motivatiebrief",
        3000,
        1,
        _ENGLISH_LETTER,
        "Kind regards,",
        "Dutch convention: a one-page motivation letter of about 350-450 words, direct and concrete: why "
        "this programme, how the candidate's background prepares them, and what they will do after.",
    ),
    "CH": StatementStyle(
        "Motivation letter",
        "Motivationsschreiben",
        3000,
        1,
        _ENGLISH_LETTER,
        "Kind regards,",
        "Swiss convention: a one-page motivation letter of about 350-450 words in formal, factual style: "
        "why this programme at this university, preparation, and goals.",
    ),
}


def statement_style(country: str) -> StatementStyle:
    return STATEMENT_STYLES.get(country.upper(), STATEMENT_STYLES["GB"])


@dataclass(frozen=True)
class _Employer:
    name: str


@dataclass(frozen=True)
class ProgrammeBrief:
    """A study programme shaped like a job posting, so the grounded writer and
    its judge can treat "the programme" as the citable ``job`` source."""

    title: str
    employer: _Employer
    location_text: str
    description_text: str


def programme_brief(programme) -> ProgrammeBrief:
    school = programme.school
    country = getattr(school.country, "name", "") if school.country_id else ""
    details = [
        f"Programme: {programme.name}",
        f"Level: {programme.get_level_display()}",
        programme.subject and f"Subject: {programme.subject}",
        programme.duration_months and f"Duration: {programme.duration_months} months",
        programme.language_of_instruction and f"Taught in: {programme.language_of_instruction}",
        school.description and f"About the institution: {school.description[:1500]}",
    ]
    return ProgrammeBrief(
        title=programme.name,
        employer=_Employer(school.name),
        location_text=", ".join(p for p in [school.city, country] if p),
        description_text="\n".join(d for d in details if d),
    )


def statement_content(
    candidate, programme, country: str, *, in_local_language: bool = False, subject: str = ""
) -> dict | None:
    """A statement of purpose for ``programme``, in ``country``'s convention,
    from the candidate's confirmed profile only. ``None`` when there is
    nothing to write from."""
    fmt = format_for(country)
    style = statement_style(country)
    local = in_local_language and bool(fmt.language) and bool(style.local_title)
    facts = _confirmed(candidate)
    writer_facts = [
        {"id": fid, "kind": kind, **data}
        for kind in ("education", "work", "certification", "test_score", "skill", "language")
        for fid, data in facts.get(kind, [])
    ]
    if not any(fact["kind"] in ("education", "work") for fact in writer_facts):
        return None
    task = (
        f"Write the body of a {style.title.lower()} for admission to the study programme given as the job "
        "(the employer is the university). Paragraphs separated by blank lines. No greeting, no sign-off, "
        "no address block: those are added for you. Cover the candidate's academic background and relevant "
        "experience (only from the facts), why this subject and this programme (cite job), and their goals "
        "after graduating, stated as intentions, not achievements. "
        f"{style.convention}"
    )
    result = write.grounded(
        task,
        style.limit,
        writer_facts,
        programme_brief(programme),
        purpose="answerpacks.statement",
        subject=subject,
        language=fmt.language if local else "",
    )
    if result is None:
        return None
    header = _header(candidate)
    title = style.local_title if local else style.title
    salutation, closing = style.salutation, style.closing
    date = timezone.localdate().strftime("%d %B %Y")
    if local:
        scaffold = _LETTER_SCAFFOLD[fmt.language]
        salutation, closing = scaffold["salutation"], scaffold["closing"]
        date = timezone.localdate().strftime("%d.%m.%Y")
    return {
        "kind": "statement",
        "format": fmt.code,
        **header,
        "date": date,
        "recipient": f"Admissions, {programme.school.name}",
        "subject": f"{title}: {programme.name}",
        "salutation": salutation,
        "paragraphs": [p.strip() for p in result.text.split("\n\n") if p.strip()],
        "closing": closing,
        "flagged": result.flagged,
        "guidance": result.guidance,
    }
