"""The education catalogue (build plan, Module 4): institutions, programmes,
their entry requirements, intakes and deadlines, and scholarships.

Every row a candidate sees carries its source and verified date
(``SourcedModel``, M4-1). Rows come from official open data first (imported by
command) and are maintained by researchers; nothing here is invented.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class Institution(SourcedModel, BaseModel):
    class Kind(models.TextChoices):
        UNIVERSITY = "university", "University"
        APPLIED = "applied_sciences", "University of applied sciences"
        COLLEGE = "college", "College"
        TRAINING = "training", "Vocational training provider"
        OTHER = "other", "Other"

    name = models.CharField(max_length=300)
    normalized_name = models.CharField(max_length=300)
    country = models.CharField(max_length=2, db_index=True)
    city = models.CharField(max_length=120, blank=True)
    kind = models.CharField(max_length=20, choices=Kind.choices, default=Kind.UNIVERSITY)
    is_public = models.BooleanField(null=True, blank=True)
    website = models.URLField(max_length=500, blank=True)
    licensed_student_sponsor = models.BooleanField(
        null=True, blank=True, help_text="UK: on the register of licensed student sponsors."
    )
    dli_number = models.CharField(
        max_length=20, blank=True, help_text="Canada: Designated Learning Institution number."
    )
    identifiers = models.JSONField(
        default=dict, blank=True, help_text='e.g. {"ukprn": "10007774", "ipeds": "166027"}'
    )

    class Meta:
        ordering = ("country", "name")
        constraints = [
            models.UniqueConstraint(fields=["country", "normalized_name"], name="one_institution_per_name")
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.country})"


class Programme(SourcedModel, BaseModel):
    class Level(models.TextChoices):
        FOUNDATION = "foundation", "Foundation"
        VOCATIONAL = "vocational", "Vocational training (Ausbildung)"
        DIPLOMA = "diploma", "Diploma or certificate"
        BACHELOR = "bachelor", "Bachelor's"
        MASTER = "master", "Master's"
        DOCTORATE = "doctorate", "Doctorate"

    class Period(models.TextChoices):
        YEAR = "year", "Per year"
        SEMESTER = "semester", "Per semester"
        TOTAL = "total", "Whole programme"

    institution = models.ForeignKey(Institution, on_delete=models.CASCADE, related_name="programmes")
    name = models.CharField(max_length=300)
    level = models.CharField(max_length=12, choices=Level.choices)
    subject = models.CharField(max_length=200, blank=True, help_text="Field of study, e.g. Computer Science")
    language = models.CharField(max_length=2, default="en", help_text="Language of instruction (ISO 639-1).")
    duration_months = models.PositiveSmallIntegerField()
    tuition_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="For international students. 0 for tuition-free.",
    )
    tuition_currency = models.CharField(max_length=3, blank=True)
    tuition_period = models.CharField(max_length=8, choices=Period.choices, default=Period.YEAR)
    url = models.URLField(max_length=1000, blank=True)
    post_study_work = models.BooleanField(
        null=True, blank=True, help_text="Leads to a post-study work permit."
    )
    pgwp_eligible = models.BooleanField(null=True, blank=True, help_text="Canada: PGWP-eligible programme.")
    shortage_subject = models.BooleanField(default=False, help_text="On the destination's shortage list.")
    recommended = models.BooleanField(
        default=False, help_text="A curated 'go for this one' pick (e.g. the nursing Ausbildung)."
    )
    training_pay = models.CharField(
        max_length=80,
        blank=True,
        help_text='Monthly training salary for a paid route, e.g. "€1,340–1,500/month". Blank for study.',
    )
    is_active = models.BooleanField(default=True)
    external_ref = models.CharField(
        max_length=80,
        blank=True,
        db_index=True,
        help_text='Where a synced row came from, e.g. "schools:<uuid>". Blank for rows entered here.',
    )

    class Meta:
        ordering = ("institution", "name")
        indexes = [models.Index(fields=["level", "is_active"])]

    def __str__(self) -> str:
        return f"{self.name}, {self.institution.name}"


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

    programme = models.ForeignKey(Programme, on_delete=models.CASCADE, related_name="requirements")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    value = models.JSONField(
        help_text='e.g. "2:1", 2.5, {"IELTS": 6.5, "TOEFL": 90}, "B2", ["computer science"], 24'
    )
    text = models.CharField(max_length=300, help_text="As the university states it.")

    def __str__(self) -> str:
        return f"{self.programme_id}: {self.kind}"


class Intake(BaseModel):
    programme = models.ForeignKey(Programme, on_delete=models.CASCADE, related_name="intakes")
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
        Institution,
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
    programmes = models.ManyToManyField(Programme, blank=True, related_name="+")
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
