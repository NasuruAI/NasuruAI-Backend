"""Compute the journey state and award XP/badges.

Progress is derived from the candidate's current state on every read; the first
time a quest's predicate turns true we stamp a ``CandidateAchievement`` (durable
XP + a "just unlocked" flag). Awarding on read keeps it idempotent and needs no
event plumbing — the journey simply reflects what the candidate has already done.
"""

from django.db import IntegrityError, transaction

from .models import CandidateAchievement
from .quests import QUESTS, level_for


def _completed(candidate) -> dict[str, bool]:
    """Which quests are done right now. ``ready`` is true when all others are."""
    done = {q.code: q.predicate(candidate) for q in QUESTS if q.code != "ready"}
    done["ready"] = all(done.values())
    return done


def state(candidate) -> dict:
    done = _completed(candidate)
    earned = {a.quest_code: a for a in candidate.achievements.all()}

    newly: list[str] = []
    for quest in QUESTS:
        if done[quest.code] and quest.code not in earned:
            try:
                with transaction.atomic():
                    CandidateAchievement.objects.create(
                        candidate=candidate, quest_code=quest.code, xp=quest.xp
                    )
                newly.append(quest.code)
            except IntegrityError:
                pass  # created concurrently; the next read reflects it

    if newly:
        earned = {a.quest_code: a for a in candidate.achievements.all()}

    xp = sum(a.xp for a in earned.values())
    level, level_name, next_xp = level_for(xp)

    quests_out = []
    for quest in QUESTS:
        is_done = quest.code in earned
        locked = any(req not in earned for req in quest.requires)
        quests_out.append(
            {
                "code": quest.code,
                "title": quest.title,
                "why": quest.why,
                "xp": quest.xp,
                "badge": quest.badge,
                "href": quest.href,
                "status": "done" if is_done else "locked" if locked else "active",
            }
        )

    badges = [
        {"code": q.code, "title": q.badge, "earned_at": earned[q.code].created_at}
        for q in QUESTS
        if q.code in earned
    ]

    return {
        "xp": xp,
        "level": level,
        "level_name": level_name,
        "next_level_xp": next_xp,
        "quests": quests_out,
        "badges": badges,
        "new_badges": newly,
    }


def mark_badges_seen(candidate) -> int:
    """Clear the 'new' flag after the UI has celebrated the unlocks."""
    return candidate.achievements.filter(seen=False).update(seen=True)
