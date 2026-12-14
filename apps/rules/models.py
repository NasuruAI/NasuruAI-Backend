"""Routes, versioned rules and eligibility results (build plan, Module 1).

Rules are data, not code: a researcher changes a threshold by drafting a new
version, a second researcher approves it, and it takes effect on its date. Old
versions are never edited, so every past result can be explained by the rules
that produced it.
"""

from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import DateRangeField, RangeOperators
from django.db import models
from django.db.models import F, Func, Q

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class Route(BaseModel):
    """A legal way to move: a visa, a permit, a study route."""

    class Family(models.TextChoices):
        WORK = "work", "Work"
        TALENT = "talent", "Talent"
        STUDY = "study", "Study"
        POST_STUDY = "post_study", "Post-study work"
        VOCATIONAL = "vocational", "Vocational training"
        JOB_SEEKER = "job_seeker", "Job seeker"
        FAMILY = "family", "Family"
        PERMANENT = "permanent", "Permanent residence"

    code = models.SlugField(max_length=64, unique=True, help_text="e.g. gb-skilled-worker")
    country = models.CharField(max_length=2, db_index=True)
    name = models.CharField(max_length=200)
    family = models.CharField(max_length=16, choices=Family.choices)
    summary = models.TextField(blank=True)
    leads_to = models.ManyToManyField("self", symmetrical=False, blank=True, related_name="reached_from")
    leads_to_pr = models.BooleanField(default=False, help_text="Can this route lead to permanent residence?")
    typical_months_to_arrival = models.PositiveSmallIntegerField(null=True, blank=True)
    guide_source = models.ForeignKey(
        "sources.Source", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    reference_sources = models.ManyToManyField(
        "sources.Source",
        blank=True,
        related_name="reference_for_routes",
        help_text=(
            "Extra official pages the grounded Q&A may quote for this route — the "
            "detail pages the guide links out to (family reunification, recognition "
            "of qualifications, a second authority's page). Empty ones are ignored "
            "until the change-watch fetches them."
        ),
    )
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("country", "display_order", "name")

    def __str__(self) -> str:
        return f"{self.country} {self.name}"


class DateRange(Func):
    function = "daterange"
    output_field = DateRangeField()


class RuleVersion(SourcedModel, BaseModel):
    """One version of one rule for one route.

    ``logic`` is JSON Logic over the candidate context (apps.rules.context) and
    may read ``{"var": "$value"}`` for ``value``. Rules in the same ``group``
    are alternatives: the group passes if any member passes (e.g. the general
    salary threshold OR the new-entrant rate).
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        IN_REVIEW = "in_review", "Awaiting a second researcher"
        PUBLISHED = "published", "Published"
        REJECTED = "rejected", "Sent back"

    route = models.ForeignKey(Route, on_delete=models.CASCADE, related_name="rules")
    key = models.SlugField(max_length=64, help_text="Stable across versions, e.g. salary_min.")
    group = models.SlugField(max_length=64, blank=True, help_text="Alternatives share a group.")
    description = models.CharField(max_length=300, help_text="Plain English, shown in the trace.")
    logic = models.JSONField()
    value = models.JSONField(null=True, blank=True)
    unit = models.CharField(max_length=16, blank=True, help_text="Currency or unit, e.g. GBP, months.")
    gap_text = models.CharField(
        max_length=300, help_text="What closes the gap, e.g. 'A job offer paying at least {value} {unit}.'"
    )
    closable = models.BooleanField(
        default=True, help_text="Can the candidate act to meet it? If not, failing it means Not eligible."
    )
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT, db_index=True)
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True, help_text="Exclusive. Set when superseded.")
    based_on = models.ForeignKey(
        "self",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="+",
        help_text="The published version this draft replaces; approval refuses a stale base.",
    )
    drafted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+"
    )
    submitted_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)

    class Meta:
        ordering = ("route", "key", "-effective_from")
        constraints = [
            # Two published versions of one rule may never cover the same day.
            ExclusionConstraint(
                name="no_overlapping_published_rule_versions",
                expressions=[
                    ("route", RangeOperators.EQUAL),
                    ("key", RangeOperators.EQUAL),
                    (
                        DateRange("effective_from", "effective_to", models.Value("[)")),
                        RangeOperators.OVERLAPS,
                    ),
                ],
                condition=Q(status="published"),
            ),
            models.CheckConstraint(
                condition=Q(effective_to__isnull=True) | Q(effective_to__gt=F("effective_from")),
                name="rule_version_range_valid",
            ),
            models.CheckConstraint(
                condition=~Q(status="published") | Q(approved_by__isnull=False),
                name="published_rule_was_approved",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.route.code}.{self.key} from {self.effective_from} [{self.status}]"

    def gap_message(self) -> str:
        return self.gap_text.replace("{value}", _display(self.value)).replace("{unit}", self.unit).strip()


def _display(value) -> str:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return f"{value:,}"
    return "" if value is None else str(value)


class NationalityGate(SourcedModel, BaseModel):
    """A route closed (or restricted) to holders of one nationality.

    Evaluated before any rule (PRD M1-9): a Nigerian choosing the US sees at
    once that study visas are suspended, with the exceptions.
    """

    class Effect(models.TextChoices):
        BLOCKED = "blocked", "Blocked"
        RESTRICTED = "restricted", "Restricted"

    route = models.ForeignKey(Route, on_delete=models.CASCADE, related_name="nationality_gates")
    nationality = models.CharField(max_length=2)
    effect = models.CharField(max_length=12, choices=Effect.choices, default=Effect.BLOCKED)
    note = models.TextField(help_text="What the restriction is and its exceptions, in plain English.")
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            ExclusionConstraint(
                name="no_overlapping_nationality_gates",
                expressions=[
                    ("route", RangeOperators.EQUAL),
                    ("nationality", RangeOperators.EQUAL),
                    (
                        DateRange("effective_from", "effective_to", models.Value("[)")),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    def __str__(self) -> str:
        return f"{self.route.code}: {self.effect} for {self.nationality}"


class RulesetVersion(models.Model):
    """A single counter that rises on every publish. Results store it, so a
    result computed under older rules can never overwrite a newer one."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    version = models.PositiveIntegerField(default=0)

    def __str__(self) -> str:
        return f"Ruleset v{self.version}"


class EligibilityResult(BaseModel):
    class Status(models.TextChoices):
        ELIGIBLE = "eligible", "Eligible"
        ELIGIBLE_IF = "eligible_if", "Eligible if…"
        NOT_ELIGIBLE = "not_eligible", "Not eligible yet"
        BLOCKED = "blocked", "Blocked for your nationality"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="eligibility"
    )
    route = models.ForeignKey(Route, on_delete=models.CASCADE, related_name="results")
    status = models.CharField(max_length=14, choices=Status.choices)
    gaps = models.JSONField(default=list)
    reasons = models.JSONField(default=list)
    trace = models.JSONField(default=list)
    uses_stale_rules = models.BooleanField(default=False)
    profile_version = models.PositiveIntegerField()
    ruleset_version = models.PositiveIntegerField()
    computed_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["candidate", "route"], name="one_result_per_route")]

    def __str__(self) -> str:
        return f"{self.candidate_id} {self.route.code}: {self.status}"


class EligibilityChange(BaseModel):
    """A result moved between categories. Drives "changes that affected me"
    and, from B15, the notification (exactly once per change)."""

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="eligibility_changes"
    )
    route = models.ForeignKey(Route, on_delete=models.CASCADE, related_name="+")
    from_status = models.CharField(max_length=14)
    to_status = models.CharField(max_length=14)
    profile_version = models.PositiveIntegerField()
    ruleset_version = models.PositiveIntegerField()
    cause = models.CharField(max_length=16, help_text="profile or rules")

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["candidate", "route", "profile_version", "ruleset_version"],
                name="one_change_per_versions",
            )
        ]

    def __str__(self) -> str:
        return f"{self.route.code}: {self.from_status} → {self.to_status}"


class PointsScheme(SourcedModel, BaseModel):
    """A points table (Canada CRS, Germany Opportunity Card, UK Skilled Worker)
    as versioned, sourced data. Calculators in apps.rules.points read ``table``;
    a changed table is a new version, never an edit, like rules."""

    class Scheme(models.TextChoices):
        CA_CRS = "ca_crs", "Canada Comprehensive Ranking System"
        DE_OPPORTUNITY_CARD = "de_opportunity_card", "Germany Opportunity Card"
        GB_SKILLED_WORKER = "gb_skilled_worker", "UK Skilled Worker points"

    scheme = models.CharField(max_length=32, choices=Scheme.choices)
    table = models.JSONField()
    effective_from = models.DateField()
    effective_to = models.DateField(null=True, blank=True)
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("scheme", "-effective_from")
        constraints = [
            ExclusionConstraint(
                name="no_overlapping_points_schemes",
                expressions=[
                    ("scheme", RangeOperators.EQUAL),
                    (
                        DateRange("effective_from", "effective_to", models.Value("[)")),
                        RangeOperators.OVERLAPS,
                    ),
                ],
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_scheme_display()} from {self.effective_from}"
