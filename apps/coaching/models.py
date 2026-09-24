"""Interview practice (build plan, Module 5, M5-7).

* :class:`QuestionSet` — researcher-maintained questions for visa, admission and
  UK credibility interviews.
* :class:`Session` — one practice interview: its questions (written from the
  job description for a job, drawn from a set otherwise).
* :class:`Attempt` — one spoken answer (transcribed on the device) and its scores.
"""

from django.db import models

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class Kind(models.TextChoices):
    JOB = "job", "Job interview"
    VISA = "visa", "Visa interview"
    ADMISSION = "admission", "Admission interview"
    CREDIBILITY = "credibility", "UK credibility interview"


class QuestionSet(SourcedModel, BaseModel):
    kind = models.CharField(max_length=12, choices=Kind.choices)
    country = models.CharField(max_length=2, blank=True, help_text="Blank: any destination.")
    route = models.ForeignKey(
        "rules.Route", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    title = models.CharField(max_length=200)
    questions = models.JSONField(help_text='[{"text": …, "why_asked": …}]')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ("kind", "country", "title")

    def __str__(self) -> str:
        return self.title


class Session(BaseModel):
    class Status(models.TextChoices):
        PREPARING = "preparing", "Preparing questions"
        READY = "ready", "Ready"
        COMPLETE = "complete", "Complete"
        FAILED = "failed", "Failed"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="coaching_sessions"
    )
    kind = models.CharField(max_length=12, choices=Kind.choices)
    job = models.ForeignKey("jobs.Job", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    route = models.ForeignKey(
        "rules.Route", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    question_set = models.ForeignKey(
        QuestionSet, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    questions = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PREPARING)
    summary = models.JSONField(default=dict, blank=True)
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    error_code = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.get_kind_display()} practice ({self.status})"


class Attempt(BaseModel):
    class Status(models.TextChoices):
        SCORING = "scoring", "Scoring"
        SCORED = "scored", "Scored"
        FAILED = "failed", "Failed"

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="attempts")
    index = models.PositiveSmallIntegerField()
    number = models.PositiveSmallIntegerField(
        default=1, help_text="1 for the first try at this question, 2 for the retry…"
    )
    transcript = models.TextField()
    duration_seconds = models.PositiveIntegerField()
    status = models.CharField(max_length=8, choices=Status.choices, default=Status.SCORING)
    scores = models.JSONField(default=dict, blank=True)
    feedback = models.TextField(blank=True)
    task_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ("index", "number")
        constraints = [
            models.UniqueConstraint(fields=["session", "index", "number"], name="one_attempt_number")
        ]

    def __str__(self) -> str:
        return f"Q{self.index + 1} try {self.number} ({self.status})"
