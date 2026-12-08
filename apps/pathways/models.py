"""The pathway planner (PRD M1-11, M0-7): "the one screen candidates pay for".

A pathway is one route, or two routes in sequence (study → post-study work →
skilled work). Pathways are ranked live from the stored eligibility results;
what is stored here is the candidate's *choice*, the to-dos that choice
implies, the sourced costs routes carry, and share links for family.
"""

import secrets

from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class RouteCost(SourcedModel, BaseModel):
    """One cost of following a route, with its source. Researcher-maintained;
    nothing here is seeded, because a guessed fee is worse than a missing one."""

    class Category(models.TextChoices):
        VISA_FEE = "visa_fee", "Visa or permit fee"
        HEALTH = "health", "Health surcharge or insurance"
        TUITION = "tuition", "Tuition"
        LIVING = "living", "Living costs"
        TEST = "test", "Tests and exams"
        CREDENTIALS = "credentials", "Credential evaluation"
        TRAVEL = "travel", "Travel"
        PROOF_OF_FUNDS = "proof_of_funds", "Proof of funds (shown, not spent)"
        OTHER = "other", "Other"

    class Per(models.TextChoices):
        ONCE = "once", "Once"
        YEAR = "year", "Per year"
        MONTH = "month", "Per month"

    route = models.ForeignKey("rules.Route", on_delete=models.CASCADE, related_name="costs")
    category = models.CharField(max_length=16, choices=Category.choices)
    label = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    currency = models.CharField(max_length=3)
    per = models.CharField(max_length=8, choices=Per.choices, default=Per.ONCE)
    quantity = models.PositiveSmallIntegerField(default=1, help_text="How many years or months to count.")
    optional = models.BooleanField(default=False)

    class Meta:
        ordering = ("route", "category", "label")
        constraints = [models.CheckConstraint(condition=Q(amount__gte=0), name="route_cost_not_negative")]

    def __str__(self) -> str:
        return f"{self.route.code}: {self.label} {self.amount} {self.currency}"


class CandidatePlan(BaseModel):
    """The pathway the candidate chose. ``steps`` are route codes in order."""

    candidate = models.OneToOneField("candidates.Candidate", on_delete=models.CASCADE, related_name="plan")
    steps = models.JSONField()
    country = models.CharField(max_length=2)
    chosen_at = models.DateTimeField()
    version = models.PositiveIntegerField(default=1)

    def __str__(self) -> str:
        return " → ".join(self.steps)


class Todo(BaseModel):
    class Status(models.TextChoices):
        OPEN = "open", "To do"
        DONE = "done", "Done"
        RESOLVED = "resolved", "No longer needed"

    class ConfirmedVia(models.TextChoices):
        """How a candidate backed "done" — so the UI can show provenance instead
        of an unprovable tick. ``PROFILE`` isn't set here: a gap the engine
        closes from the profile becomes RESOLVED through ``sync_todos``."""

        DOCUMENT = "document", "A document from the vault"
        SELF = "self", "Confirmed by the candidate"

    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="todos")
    key = models.CharField(max_length=160, help_text="route code + gap key; stable across recomputes.")
    title = models.CharField(max_length=300)
    detail = models.TextField(blank=True)
    route = models.ForeignKey(
        "rules.Route", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN)
    sort_order = models.PositiveSmallIntegerField(default=100)
    done_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)

    # Whether the gap is "we're missing a fact about you" (profile can close it
    # for real) rather than "you genuinely don't have this yet". Drives the UI's
    # "Update your profile" vs "Attach a document / Confirm" affordance.
    is_unknown = models.BooleanField(default=False)
    # Proof behind a DONE todo (self-service): how it was confirmed, the backing
    # vault document if any, and an optional note. Cleared when re-opened.
    confirmed_via = models.CharField(max_length=10, choices=ConfirmedVia.choices, blank=True)
    evidence_document = models.ForeignKey(
        "candidates.CandidateDocument",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
    )
    evidence_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ("status", "sort_order", "created_at")
        constraints = [models.UniqueConstraint(fields=["candidate", "key"], name="one_todo_per_key")]

    def __str__(self) -> str:
        return self.title


def _token() -> str:
    return secrets.token_urlsafe(24)


class ShareLink(BaseModel):
    """Read-only view of the plan for a parent or sponsor (ui/web.md §13).
    Shows the plan, costs and progress; never documents, answers or facts."""

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="share_links"
    )
    token = models.CharField(max_length=64, unique=True, default=_token)
    revoked_at = models.DateTimeField(null=True, blank=True)
    last_viewed_at = models.DateTimeField(null=True, blank=True)
    view_count = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["candidate"], condition=Q(revoked_at__isnull=True), name="one_live_share_link"
            )
        ]

    def __str__(self) -> str:
        return f"Share link for {self.candidate_id}{' (revoked)' if self.revoked_at else ''}"
