"""How well a job fits this candidate, with the reasons in words (PRD M2-4).

Computed at search time from the confirmed profile only. No hidden inputs:
every point is explained. The weights:

* title match 45: the job title against the candidate's work titles and
  chosen occupation;
* skills 40: the candidate's confirmed skills found in the posting;
* salary 15: whether the salary clears the visa threshold (from verification).

One hard filter: a job that requires German the candidate doesn't have (below
B2) is left out, and the count of such jobs is shown, not silently hidden.
``Job.embedding`` is reserved for semantic similarity once an embeddings
provider is chosen (Anthropic has no embeddings API); until then fit uses none.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from .models import Job, JobCheck
from .normalize import normalize_title

TITLE_WEIGHT = 45
SKILL_WEIGHT = 40
SALARY_WEIGHT = 15
SKILLS_FOR_FULL_MARKS = 6

_LEVELS = {"A1": 1, "A2": 2, "B1": 3, "B2": 4, "C1": 5, "C2": 6, "native": 7}
_GERMAN_REQUIRED = re.compile(
    r"(flie(ß|ss)ende?n?\s+deutsch|sehr\s+gute\s+deutsch|verhandlungssicher\w*\s+deutsch|deutsch\s*\(?\s*(c1|c2|b2)"
    r"|deutschkenntnisse|deutsch\s+in\s+wort\s+und\s+schrift|fluent\s+(in\s+)?german|german\s*\(?\s*(c1|c2|b2)"
    r"|(business|native)[\s-]+(level\s+)?german|german\s+(is\s+)?(required|essential|mandatory))",
    re.I,
)
_GERMAN_WORDS = {
    "und",
    "die",
    "der",
    "das",
    "wir",
    "sie",
    "mit",
    "für",
    "ist",
    "auf",
    "eine",
    "ein",
    "du",
    "dich",
    "bei",
    "unsere",
}
_WORD = re.compile(r"[a-zäöüß]+", re.I)


@dataclass
class Fit:
    score: int
    reasons: list[str] = field(default_factory=list)
    excluded: str = ""  # why the job is left out for this candidate, if it is
    #: The score, factor by factor: {key, label, points, max, detail} (WhyRankPanel).
    factors: list[dict] = field(default_factory=list)
    #: Must-haves checked before scoring: {key, label, passed, detail}.
    hard_filters: list[dict] = field(default_factory=list)


@dataclass
class Profile:
    """The parts of the confirmed profile fit reads, prepared once per search."""

    titles: list[str]
    skills: list[str]
    german_level: int

    @classmethod
    def from_confirmed(cls, profile: dict) -> Profile:
        titles = [normalize_title(work.get("title", "")) for work in profile.get("work", [])]
        if profile.get("occupation"):
            titles.append(normalize_title(profile["occupation"]["title"]))
        skills = {skill.strip().lower() for skill in profile.get("skills", []) if skill.strip()}
        for work in profile.get("work", []):
            skills.update(skill.strip().lower() for skill in work.get("skills", []) if skill.strip())
        german = max(
            (
                _LEVELS.get(lang.get("level"), 0)
                for lang in profile.get("languages", [])
                if lang.get("language", "").strip().lower() in ("german", "deutsch", "de")
            ),
            default=0,
        )
        return cls([title for title in titles if title], sorted(skills), german)


def requires_german(job: Job) -> bool:
    text = f"{job.title}\n{job.description_text}"
    if _GERMAN_REQUIRED.search(text):
        return True
    words = [word.lower() for word in _WORD.findall(job.description_text[:4000])]
    # A posting written in German expects German at work.
    return len(words) >= 40 and sum(word in _GERMAN_WORDS for word in words) / len(words) > 0.08


def _title_score(job: Job, profile: Profile) -> tuple[int, str]:
    if not profile.titles:
        return 0, "Add your work history to see how your experience matches."
    best_title, best = max(
        ((title, SequenceMatcher(None, job.normalized_title, title).ratio()) for title in profile.titles),
        key=lambda pair: pair[1],
    )
    # Token overlap catches "Senior Data Analyst" vs "Data Analyst II".
    job_words, their_words = set(job.normalized_title.split()), set(best_title.split())
    overlap = len(job_words & their_words) / max(len(job_words | their_words), 1)
    ratio = max(best, overlap)
    points = round(TITLE_WEIGHT * min(1.0, ratio / 0.85))
    if ratio >= 0.7:
        return points, f"Close to your experience as {best_title}."
    if ratio >= 0.4:
        return points, f"Related to your experience as {best_title}."
    return points, "A different role from your work history."


def _skill_score(job: Job, profile: Profile) -> tuple[int, str, list[str]]:
    text = f" {job.title} {job.description_text} ".lower()
    matched = [
        skill for skill in profile.skills if re.search(rf"(?<![\w+#]){re.escape(skill)}(?![\w+#])", text)
    ]
    if not profile.skills:
        return 0, "Add your skills to see which ones this job asks for.", []
    points = round(SKILL_WEIGHT * min(1.0, len(matched) / SKILLS_FOR_FULL_MARKS))
    if matched:
        shown = ", ".join(matched[:5]) + ("…" if len(matched) > 5 else "")
        return points, f"Asks for {len(matched)} of your skills: {shown}.", matched
    return points, "None of your listed skills are named in the posting.", matched


def _salary_score(job: Job) -> tuple[int, str]:
    salary = next(
        (check for check in job.checks.all() if check.kind == JobCheck.Check.SALARY_THRESHOLD), None
    )
    if salary is None or salary.outcome == JobCheck.Outcome.UNKNOWN:
        return SALARY_WEIGHT // 2, "Salary against the visa threshold: not known."
    if salary.outcome == JobCheck.Outcome.PASS:
        return SALARY_WEIGHT, "Salary meets the visa threshold."
    return 0, "Salary is below the visa threshold."


def compute(job: Job, profile: Profile) -> Fit:
    hard_filters = []
    if job.country == "DE" and requires_german(job):
        passed = profile.german_level >= _LEVELS["B2"]
        hard_filters.append(
            {
                "key": "german",
                "label": "German at B2 or above",
                "passed": passed,
                "detail": "The posting asks for it"
                + ("; your profile shows it." if passed else "; your profile doesn't show it yet."),
            }
        )
        if not passed:
            return Fit(0, ["Requires German at B2 or above."], excluded="german", hard_filters=hard_filters)
    title_points, title_reason = _title_score(job, profile)
    skill_points, skill_reason, _ = _skill_score(job, profile)
    salary_points, salary_reason = _salary_score(job)
    factors = [
        {
            "key": "title",
            "label": "Your experience",
            "points": title_points,
            "max": TITLE_WEIGHT,
            "detail": title_reason,
        },
        {
            "key": "skills",
            "label": "Your skills",
            "points": skill_points,
            "max": SKILL_WEIGHT,
            "detail": skill_reason,
        },
        {
            "key": "salary",
            "label": "Salary against the visa threshold",
            "points": salary_points,
            "max": SALARY_WEIGHT,
            "detail": salary_reason,
        },
    ]
    return Fit(
        title_points + skill_points + salary_points,
        [title_reason, skill_reason, salary_reason],
        factors=factors,
        hard_filters=hard_filters,
    )
