"""Study search data (build plan, Module 4): entry requirements, intakes and
deadlines, and scholarships.

The programmes and institutions themselves are the agency's
(``apps.schools.Programme`` and ``School``): one table, shared with the agency,
so nothing is copied. What only study search needs hangs off them here.

Every row a candidate sees carries its source and verified date
(``SourcedModel``, M4-1); nothing here is invented.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class Requirement(BaseModel):
    """One entry requirement of a programme, checked against the candidate."""

    class Kind(models.TextChoices):
        PRIOR_LEVEL = "prior_level", "Previous qualification"
        UK_CLASS = "uk_class", "Minimum degree class (UK scale)"
        GERMAN_GRADE = "german_grade", "Minimum grade (German scale, lower is better)"
        ENGLISH_TEST = "english_test", "English test score"
        GERMAN_LEVEL = "german_level", "German level (CEFR)"
        SUBJECT = "subject", "Subject background"
        WORK_EXPERIENCE = "work_experience", "Work experience (months)"
        OTHER = "other", "Other (checked by the university)"

    programme = models.ForeignKey(
        "schools.Programme", on_delete=models.CASCADE, related_name="entry_requirements"
    )
    kind = models.CharField(max_length=16, choices=Kind.choices)
    value = models.JSONField(
        help_text='e.g. "2:1", 2.5, {"IELTS": 6.5, "TOEFL": 90}, "B2", ["computer science"], 24'
    )
    text = models.CharField(max_length=300, help_text="As the university states it.")

    def __str__(self) -> str:
        return f"{self.programme_id}: {self.kind}"


class Intake(BaseModel):
    programme = models.ForeignKey("schools.Programme", on_delete=models.CASCADE, related_name="study_intakes")
    starts_on = models.DateField()
    applications_open = models.DateField(null=True, blank=True)
    deadline = models.DateField(null=True, blank=True, help_text="For international applicants.")
    deadline_note = models.CharField(
        max_length=200, blank=True, help_text="e.g. via uni-assist; rolling admissions"
    )

    class Meta:
        ordering = ("starts_on",)
        constraints = [
            models.UniqueConstraint(fields=["programme", "starts_on"], name="one_intake_per_start"),
            models.CheckConstraint(
                condition=Q(deadline__isnull=True) | Q(deadline__lte=models.F("starts_on")),
                name="deadline_before_start",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.programme_id} starting {self.starts_on}"


class Scholarship(SourcedModel, BaseModel):
    name = models.CharField(max_length=200)
    provider = models.CharField(max_length=200)
    countries = models.JSONField(default=list, help_text="Destination ISO codes where it can be used.")
    levels = models.JSONField(default=list, help_text="Programme levels it funds.")
    nationalities = models.JSONField(
        default=list, help_text='Eligible nationalities (ISO), or ["*"] for any.'
    )
    excluded_nationalities = models.JSONField(default=list, blank=True)
    institution = models.ForeignKey(
        "schools.School",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="scholarships",
        help_text="For a university's own award.",
    )
    value_text = models.CharField(max_length=300, blank=True, help_text="As the provider states it.")
    value_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="A fixed amount off the cost, when there is one.",
    )
    value_currency = models.CharField(max_length=3, blank=True)
    covers_full_tuition = models.BooleanField(default=False)
    automatic = models.BooleanField(
        default=False, help_text="Given to every admitted student who qualifies (not competitive)."
    )
    awards_count = models.PositiveIntegerField(null=True, blank=True)
    deadline = models.DateField(null=True, blank=True)
    return_home_required = models.BooleanField(null=True, blank=True)
    return_home_note = models.CharField(max_length=300, blank=True)
    url = models.URLField(max_length=1000, blank=True)
    is_active = models.BooleanField(default=True)
    featured = models.BooleanField(
        default=False,
        help_text="Pin to the top of the scholarships page and show in the /ai home pop-up.",
    )

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(fields=["name", "provider"], name="one_scholarship_per_provider")
        ]

    def __str__(self) -> str:
        return self.name


class AgencyHandoff(BaseModel):
    """A candidate asking the agency to handle their applications (US-404, M4-7).

    Created only with explicit consent to a specific version of the disclosure
    that the agency is a sister company and may earn a commission from schools.
    Until then, nothing about the candidate reaches the agency."""

    class Status(models.TextChoices):
        REQUESTED = "requested", "Requested"
        IN_PROGRESS = "in_progress", "In progress"
        CLOSED = "closed", "Closed"
        WITHDRAWN = "withdrawn", "Withdrawn by the candidate"

    OPEN = (Status.REQUESTED, Status.IN_PROGRESS)

    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="handoffs")
    programmes = models.ManyToManyField("schools.Programme", blank=True, related_name="+")
    message = models.TextField(blank=True, max_length=2000)
    disclosure_version = models.CharField(max_length=20)
    consented_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.REQUESTED, db_index=True)
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    staff_note = models.TextField(blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["candidate"],
                condition=models.Q(status__in=["requested", "in_progress"]),
                name="one_open_handoff_per_candidate",
            )
        ]

    def __str__(self) -> str:
        return f"Handoff {self.pk} ({self.status})"
