"""Verified jobs (build plan, Module 2): fewer, better jobs is the product.

* :class:`Employer` — one per (normalised name, country), with its registry
  status.
* :class:`SponsorRegisterEntry` — a row of an official register of employers
  allowed to sponsor (UK licensed sponsors, the IND's recognised sponsors,
  Canada's positive LMIA list, US LCA data), imported from the publisher's file.
* :class:`Job` — postings from every feed, deduplicated. Carries its trust
  score and whether a candidate may see it.
* :class:`JobCheck` — each verification check, with the evidence behind it.
* :class:`OfferCheck` — an offer or CoS a candidate pasted or uploaded, with
  its checks and verdict (M2-9).
* :class:`ScamReport` — a report against a job, an employer or a checked offer;
  staff review it, and confirmed reports feed the public scam list (M2-10).
* :class:`DomainRecord` — when a sender's domain was registered (RDAP), cached.
"""

import posixpath

from django.conf import settings
from django.contrib.postgres.indexes import GinIndex
from django.db import models
from django.db.models import Q
from pgvector.django import VectorField

from apps.core.models import BaseModel
from apps.core.storage import safe_extension
from apps.sources.models import SourcedModel

EMBEDDING_DIMENSIONS = 1024


class Employer(BaseModel):
    class RegistryStatus(models.TextChoices):
        UNKNOWN = "unknown", "Not checked"
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Dissolved or inactive"
        NOT_FOUND = "not_found", "Not found"

    name = models.CharField(max_length=200)
    normalized_name = models.CharField(max_length=200, db_index=True)
    country = models.CharField(max_length=2, blank=True)
    domain = models.CharField(max_length=253, blank=True, help_text="The employer's own website domain.")
    registry_status = models.CharField(
        max_length=10, choices=RegistryStatus.choices, default=RegistryStatus.UNKNOWN
    )
    registry_name = models.CharField(max_length=200, blank=True)
    registry_number = models.CharField(max_length=40, blank=True)
    registry_checked_at = models.DateTimeField(null=True, blank=True)
    is_blocked = models.BooleanField(default=False, help_text="Confirmed scam or sham employer: never shown.")
    moderation_note = models.TextField(blank=True)

    class Meta:
        ordering = ("name",)
        constraints = [
            models.UniqueConstraint(
                fields=["normalized_name", "country"], name="one_employer_per_name_country"
            )
        ]

    def __str__(self) -> str:
        return f"{self.name} ({self.country or '?'})"


class SponsorRegisterEntry(SourcedModel, BaseModel):
    class Register(models.TextChoices):
        UK_WORKERS = "uk_workers", "UK register of licensed sponsors: workers"
        NL_IND = "nl_ind", "IND public register of recognised sponsors"
        CA_LMIA = "ca_lmia", "Canada positive LMIA employers"
        US_LCA = "us_lca", "US H-1B / LCA disclosure data"

    #: Which register answers "can this employer sponsor?" in each country.
    FOR_COUNTRY = {
        "GB": Register.UK_WORKERS,
        "NL": Register.NL_IND,
        "CA": Register.CA_LMIA,
        "US": Register.US_LCA,
    }

    register = models.CharField(max_length=12, choices=Register.choices)
    organisation_name = models.CharField(max_length=300)
    normalized_name = models.CharField(max_length=200)
    town = models.CharField(max_length=120, blank=True)
    rating = models.CharField(max_length=80, blank=True, help_text="e.g. Worker (A rating)")
    routes = models.JSONField(default=list, help_text="e.g. ['Skilled Worker']")

    class Meta:
        indexes = [models.Index(fields=["register", "normalized_name"])]

    def __str__(self) -> str:
        return f"{self.get_register_display()}: {self.organisation_name}"


class Job(BaseModel):
    class Band(models.TextChoices):
        HIGH = "high", "High trust"
        VERIFIED = "verified", "Verified"
        CAUTION = "caution", "Caution"
        HIDDEN = "hidden", "Hidden"
        UNCHECKED = "unchecked", "Not checked yet"

    canonical_key = models.CharField(max_length=64, unique=True)
    employer = models.ForeignKey(Employer, on_delete=models.CASCADE, related_name="jobs")
    title = models.CharField(max_length=300)
    normalized_title = models.CharField(max_length=300)
    country = models.CharField(max_length=2, db_index=True)
    location_text = models.CharField(max_length=500, blank=True)
    remote = models.BooleanField(null=True, blank=True)
    employment_type = models.CharField(max_length=40, blank=True)
    description_html = models.TextField(blank=True)
    description_text = models.TextField(blank=True)
    apply_url = models.URLField(max_length=1000, blank=True)
    apply_domain = models.CharField(max_length=253, blank=True)
    salary_min = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    salary_max = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    salary_currency = models.CharField(max_length=3, blank=True)
    salary_period = models.CharField(max_length=10, blank=True)
    salary_is_estimate = models.BooleanField(default=False)
    posted_at = models.DateTimeField(null=True, blank=True)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)

    trust_score = models.PositiveSmallIntegerField(null=True, blank=True)
    trust_band = models.CharField(max_length=10, choices=Band.choices, default=Band.UNCHECKED)
    checked_at = models.DateTimeField(null=True, blank=True)
    visible = models.BooleanField(default=False, db_index=True, help_text="Trust ≥ 60, open, not hidden.")
    hidden_by_moderator = models.BooleanField(default=False)
    moderation_note = models.TextField(blank=True)
    embedding = VectorField(dimensions=EMBEDDING_DIMENSIONS, null=True, blank=True)

    class Meta:
        ordering = ("-posted_at",)
        indexes = [
            models.Index(fields=["country", "visible", "trust_score"], name="job_listing"),
            GinIndex(fields=["normalized_title"], name="job_title_trgm", opclasses=["gin_trgm_ops"]),
        ]

    def __str__(self) -> str:
        return f"{self.title} — {self.employer.name}"


class JobSource(models.Model):
    """Which ingested postings a job was built from (one posting can feed one
    job per destination country)."""

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="sources")
    posting = models.ForeignKey("ingestion.RawPosting", on_delete=models.CASCADE, related_name="jobs")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["job", "posting"], name="one_link_per_job_posting")]

    def __str__(self) -> str:
        return f"{self.job_id} ← {self.posting_id}"


class JobCheck(BaseModel):
    class Check(models.TextChoices):
        COMPANY_REAL = "company_real", "Company exists and is active"
        CAN_SPONSOR = "can_sponsor", "Employer can sponsor"
        ON_EMPLOYER_SITE = "on_employer_site", "Posted on the employer's own site"
        SALARY_THRESHOLD = "salary_threshold", "Salary meets the visa threshold"
        SCAM_FLAGS = "scam_flags", "No scam red flags"

    class Outcome(models.TextChoices):
        PASS = "pass", "Passed"
        FAIL = "fail", "Failed"
        UNKNOWN = "unknown", "Not known yet"

    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="checks")
    kind = models.CharField(max_length=20, choices=Check.choices)
    outcome = models.CharField(max_length=8, choices=Outcome.choices)
    points = models.PositiveSmallIntegerField()
    max_points = models.PositiveSmallIntegerField()
    evidence = models.TextField()
    source_url = models.URLField(max_length=1000, blank=True)
    checked_at = models.DateTimeField()

    class Meta:
        ordering = ("kind",)
        constraints = [models.UniqueConstraint(fields=["job", "kind"], name="one_result_per_job_check")]

    def __str__(self) -> str:
        return f"{self.job_id} {self.kind}: {self.outcome}"


class SavedJob(BaseModel):
    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="saved_jobs")
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="+")

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=["candidate", "job"], name="one_save_per_job")]

    def __str__(self) -> str:
        return f"{self.candidate_id} saved {self.job_id}"


class JobAlertSettings(BaseModel):
    """How a candidate wants new matching jobs announced (US-204, M2-7).

    Channels come from the notification preferences for ``job_alert``; this
    holds what makes a match worth a message and how often."""

    STRONG_FIT = 70

    candidate = models.OneToOneField(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="job_alert_settings"
    )
    enabled = models.BooleanField(default=True)
    min_fit = models.PositiveSmallIntegerField(
        default=STRONG_FIT, help_text="Fit score (0-100) a new job needs to be announced."
    )
    max_jobs = models.PositiveSmallIntegerField(default=5, help_text="Jobs listed in one digest.")
    last_digest_on = models.DateField(null=True, blank=True)

    def __str__(self) -> str:
        return f"Job alerts for {self.candidate_id}"


class JobSearch(BaseModel):
    """A saved search (web.md §7.1 "Save search → alert rule"). With alerts on,
    the daily digest announces only jobs that match one of these; with none
    saved, it announces every strong match in the destination."""

    MAX_PER_CANDIDATE = 10

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="job_searches"
    )
    name = models.CharField(max_length=80)
    filters = models.JSONField(default=dict, help_text="apps.jobs.filters.Filters, as a dict.")
    alerts = models.BooleanField(default=True)

    class Meta:
        ordering = ("created_at",)

    def __str__(self) -> str:
        return self.name


class JobApplyClick(BaseModel):
    """ "Apply on the employer's site" was opened (web.md §7.2). One row per
    click: it shows when someone last went to apply, and feeds the tracker's
    "Did you apply?" prompt."""

    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="+")
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="apply_clicks")

    class Meta:
        indexes = [models.Index(fields=["candidate", "job", "-created_at"], name="apply_click_lookup")]

    def __str__(self) -> str:
        return f"{self.candidate_id} → {self.job_id}"


class JobAlertSent(BaseModel):
    """One row per job announced to a candidate: never the same job twice."""

    candidate = models.ForeignKey("candidates.Candidate", on_delete=models.CASCADE, related_name="+")
    job = models.ForeignKey(Job, on_delete=models.CASCADE, related_name="+")
    digest_on = models.DateField()
    fit_score = models.PositiveSmallIntegerField()

    class Meta:
        ordering = ("-created_at",)
        constraints = [models.UniqueConstraint(fields=["candidate", "job"], name="one_alert_per_job")]

    def __str__(self) -> str:
        return f"{self.job_id} announced to {self.candidate_id}"


def offer_check_path(instance, filename: str) -> str:
    """Under the candidate's own prefix, like every file a candidate owns
    (apps.candidates.models.candidate_document_path)."""
    return posixpath.join(
        "candidates", str(instance.candidate_id), "offer-checks", f"{instance.pk}.{safe_extension(filename)}"
    )


class OfferCheck(BaseModel):
    class Status(models.TextChoices):
        CHECKING = "checking", "Checking"
        DONE = "done", "Done"
        FAILED = "failed", "Could not be checked"

    class Verdict(models.TextChoices):
        GENUINE = "genuine", "Looks genuine"
        CAUTION = "caution", "Caution"
        SCAM = "scam", "Likely scam"

    candidate = models.ForeignKey(
        "candidates.Candidate",
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name="offer_checks",
        help_text="Null for an anonymous public free-tool check (web.md §3).",
    )
    text = models.TextField(blank=True, help_text="What the candidate pasted.")
    file = models.FileField(upload_to=offer_check_path, max_length=300, blank=True)
    content_type = models.CharField(max_length=100, blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.CHECKING)
    verdict = models.CharField(max_length=8, choices=Verdict.choices, blank=True)
    extracted = models.JSONField(
        default=dict, blank=True, help_text="What the offer says: company, sender, fees…"
    )
    results = models.JSONField(default=list, blank=True, help_text="Each check: outcome, evidence, source.")
    employer = models.ForeignKey(
        Employer, null=True, blank=True, on_delete=models.SET_NULL, related_name="offer_checks"
    )
    task_id = models.UUIDField(null=True, blank=True)
    error = models.CharField(max_length=300, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    saved_document = models.ForeignKey(
        "candidates.CandidateDocument",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="+",
        help_text="The offer, kept in the candidate's documents (web.md §7.4).",
    )

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            models.CheckConstraint(
                condition=~Q(status="done") | ~Q(verdict=""), name="finished_check_has_verdict"
            ),
        ]

    def __str__(self) -> str:
        return f"Offer check {self.pk} ({self.verdict or self.status})"


class DomainRecord(BaseModel):
    class Status(models.TextChoices):
        FOUND = "found", "Found"
        NOT_FOUND = "not_found", "Not registered"
        FAILED = "failed", "Lookup failed"

    domain = models.CharField(max_length=253, unique=True)
    status = models.CharField(max_length=10, choices=Status.choices)
    registered_at = models.DateTimeField(null=True, blank=True)
    checked_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"{self.domain}: {self.registered_at or self.status}"


class ScamReport(BaseModel):
    class Status(models.TextChoices):
        OPEN = "open", "Awaiting review"
        CONFIRMED = "confirmed", "Confirmed scam"
        DISMISSED = "dismissed", "Dismissed"

    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    anonymous = models.BooleanField(default=True, help_text="Never show who reported it.")
    consent_to_publish = models.BooleanField(
        default=False, help_text="The reporter agreed to the public scam list."
    )
    job = models.ForeignKey(Job, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports")
    employer = models.ForeignKey(
        Employer, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports"
    )
    offer_check = models.ForeignKey(
        OfferCheck, null=True, blank=True, on_delete=models.SET_NULL, related_name="reports"
    )
    company_name = models.CharField(max_length=200, blank=True)
    normalized_company = models.CharField(max_length=200, blank=True, db_index=True)
    sender_domain = models.CharField(max_length=253, blank=True, db_index=True)
    details = models.TextField(blank=True, help_text="The reporter's words. Staff only.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.OPEN, db_index=True)
    reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    review_note = models.TextField(blank=True)
    public_summary = models.CharField(
        max_length=300, blank=True, help_text="Written by staff for the public list."
    )
    published = models.BooleanField(default=False)

    class Meta:
        ordering = ("-created_at",)
        constraints = [
            # "Independent" reports: one per person per job, and per checked offer.
            models.UniqueConstraint(
                fields=["reporter", "job"], condition=Q(job__isnull=False), name="one_report_per_reporter_job"
            ),
            models.UniqueConstraint(
                fields=["reporter", "offer_check"],
                condition=Q(offer_check__isnull=False),
                name="one_report_per_offer_check",
            ),
            models.CheckConstraint(
                condition=~Q(published=True) | Q(status="confirmed", consent_to_publish=True),
                name="only_confirmed_consented_reports_are_public",
            ),
        ]

    def __str__(self) -> str:
        return f"Report {self.pk} ({self.status})"
