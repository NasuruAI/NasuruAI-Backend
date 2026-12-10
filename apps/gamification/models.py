"""What the journey (gamification) layer persists.

Quest *definitions* live in code ([quests.py]); progress is *derived* from the
candidate's real state (profile, plan, language facts, documents, to-dos). The
only thing worth storing is the moment a quest is first completed — so XP and
badges are durable (a later profile edit can't un-earn them) and we can show the
"just unlocked" moment once.
"""

from django.db import models

from apps.core.models import BaseModel


class CandidateAchievement(BaseModel):
    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="achievements"
    )
    quest_code = models.CharField(max_length=40)
    xp = models.PositiveIntegerField()
    # False until the UI has shown the "unlocked!" celebration for this badge.
    seen = models.BooleanField(default=False)

    class Meta:
        ordering = ("created_at",)
        constraints = [
            models.UniqueConstraint(fields=["candidate", "quest_code"], name="one_achievement_per_quest")
        ]

    def __str__(self) -> str:
        return f"{self.candidate_id}: {self.quest_code} (+{self.xp} XP)"
