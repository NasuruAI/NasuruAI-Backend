"""The quest line — the game's content, in code.

Each quest is a milestone on the road to Germany (with the Ausbildung/nursing
journey in mind): what it is, why it matters, the XP and badge it grants, and a
predicate that reads the candidate's *existing* state so progress needs no new
tracking. Reaching German B2 is the hero quest — it's the hard gate, so it's
worth the most.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

# CEFR levels as the candidate's language facts record them, ranked.
CEFR = {"a1": 1, "a2": 2, "b1": 3, "b2": 4, "c1": 5, "c2": 6, "native": 7}
GERMAN_NAMES = {"german", "deutsch", "de"}


def german_rank(candidate) -> int:
    """The best confirmed German level the candidate holds, as a CEFR rank (0 = none)."""
    best = 0
    for fact in candidate.facts.filter(kind="language", status="confirmed"):
        data = fact.data or {}
        if str(data.get("language", "")).strip().lower() in GERMAN_NAMES:
            best = max(best, CEFR.get(str(data.get("level", "")).strip().lower(), 0))
    return best


def _has_plan(candidate) -> bool:
    from apps.pathways.models import CandidatePlan

    return CandidatePlan.objects.filter(candidate=candidate).exists()


def _training_place(candidate) -> bool:
    # The de-ausbildung "training place" gap, closed either way (done or resolved).
    return candidate.todos.filter(key__endswith=":training_place", status__in=("done", "resolved")).exists()


@dataclass(frozen=True)
class Quest:
    code: str
    title: str
    why: str
    xp: int
    badge: str
    predicate: Callable[[Any], bool]
    href: str = ""
    requires: tuple[str, ...] = field(default_factory=tuple)


# Ordered; `ready` is evaluated specially (all others done) in services.state.
QUESTS: list[Quest] = [
    Quest(
        "profile",
        "Complete your profile",
        "Your plan and your matches are only as good as what we know about you.",
        100,
        "Explorer",
        lambda c: c.onboarding_completed_at is not None,
        href="/ai/profile",
    ),
    Quest(
        "plan_chosen",
        "Choose your pathway",
        "Pick the route you're aiming for — Ausbildung, Blue Card or another.",
        100,
        "Planner",
        _has_plan,
        href="/ai/plan/pathways",
    ),
    Quest(
        "documents",
        "Add your first document",
        "Your passport, school certificate and CV are the start of every application.",
        100,
        "Organised",
        lambda c: c.documents.exists(),
        href="/ai/documents",
    ),
    Quest(
        "german_b1",
        "Reach German B1",
        "Halfway to the language gate — most of the hard work on the way to B2.",
        150,
        "Sprachstarter",
        lambda c: german_rank(c) >= CEFR["b1"],
        href="/ai/journey",
    ),
    Quest(
        "german_b2",
        "Reach German B2",
        "The gate nursing and most Ausbildung schools require. Clear this and the door opens.",
        300,
        "B2 Champion",
        lambda c: german_rank(c) >= CEFR["b2"],
        href="/ai/journey",
        requires=("german_b1",),
    ),
    Quest(
        "training_place",
        "Secure a training place",
        "An Ausbildungsvertrag with a German employer — what the visa is issued for.",
        200,
        "Placed",
        _training_place,
        href="/ai/study?level=vocational",
    ),
    Quest(
        "ready",
        "Application-ready",
        "Everything in place — time to apply.",
        200,
        "Ready to apply",
        lambda c: False,  # computed in services.state (all other quests done)
        href="/ai/plan",
        requires=("profile", "plan_chosen", "documents", "german_b2", "training_place"),
    ),
]

QUESTS_BY_CODE = {q.code: q for q in QUESTS}

# XP thresholds and the level name each unlocks. Max reachable XP is 1150.
LEVELS: list[tuple[int, str]] = [
    (0, "Explorer"),
    (150, "Getting ready"),
    (400, "Preparing"),
    (700, "Applicant"),
    (1000, "Almost there"),
    (1150, "Ready"),
]


def level_for(xp: int) -> tuple[int, str, int | None]:
    """Return (level_index starting at 1, level_name, xp_at_next_level_or_None)."""
    index = 0
    for i, (threshold, _name) in enumerate(LEVELS):
        if xp >= threshold:
            index = i
    next_xp = LEVELS[index + 1][0] if index + 1 < len(LEVELS) else None
    return index + 1, LEVELS[index][1], next_xp
