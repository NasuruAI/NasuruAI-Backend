"""Where job postings come from (build plan, Module 2 discovery sources).

* :class:`Feed` — one thing we poll: an employer's public ATS board
  (Greenhouse, Lever, Ashby) or a saved search on a job API (Adzuna).
* :class:`RawPosting` — a posting as the source published it, normalised into
  common fields. Verification (B9) turns these into jobs; nothing here is
  shown to a candidate unverified.
* :class:`IngestionRun` — one poll, with its counts and outcome.

LinkedIn, Indeed and Glassdoor are deliberately not providers: their terms
forbid scraping. Candidates are linked out to them instead.
"""

from django.db import models

from apps.core.models import BaseModel


class Feed(BaseModel):
    class Provider(models.TextChoices):
        GREENHOUSE = "greenhouse", "Greenhouse board"
        LEVER = "lever", "Lever board"
        ASHBY = "ashby", "Ashby board"
        ADZUNA = "adzuna", "Adzuna search"

    #: Providers that return an employer's complete list: a posting missing
    #: from a poll has closed. Search APIs return a slice, so absence means
    #: nothing until it has lasted a while.
    COMPLETE_LISTING = {Provider.GREENHOUSE, Provider.LEVER, Provider.ASHBY}

    class Status(models.TextChoices):
        NEW = "new", "Not polled yet"
        OK = "ok", "OK"
        FAILING = "failing", "Failing"
        NOT_FOUND = "not_found", "Board not found"

    provider = models.CharField(max_length=16, choices=Provider.choices)
    identifier = models.CharField(
        max_length=200, help_text="Board token (e.g. 'stripe') or a label for a search."
    )
    employer_name = models.CharField(max_length=200, blank=True, help_text="For employer boards.")
    params = models.JSONField(
        default=dict, blank=True, help_text='Search feeds: {"country": "gb", "what": "data analyst"}.'
    )
    country_hint = models.CharField(max_length=2, blank=True)
    is_active = models.BooleanField(default=True)
    poll_interval_hours = models.PositiveSmallIntegerField(default=8)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.NEW)
    last_polled_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)
    open_postings = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ("provider", "identifier")
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "identifier"], name="one_feed_per_provider_identifier"
            )
        ]

    def __str__(self) -> str:
        return f"{self.get_provider_display()}: {self.employer_name or self.identifier}"


class RawPosting(BaseModel):
    feed = models.ForeignKey(Feed, on_delete=models.CASCADE, related_name="postings")
    external_id = models.CharField(max_length=200)
    title = models.CharField(max_length=300)
    company = models.CharField(max_length=200)
    location_text = models.CharField(max_length=500, blank=True)
    countries = models.JSONField(default=list, help_text="ISO codes detected from the location text.")
    remote = models.BooleanField(null=True, blank=True)
    employment_type = models.CharField(max_length=40, blank=True)
    department = models.CharField(max_length=200, blank=True)
    description_html = models.TextField(blank=True, help_text="Sanitised.")
    description_text = models.TextField(blank=True)
    apply_url = models.URLField(max_length=1000, blank=True)
    listing_url = models.URLField(max_length=1000, blank=True)
    posted_at = models.DateTimeField(null=True, blank=True)
    salary_min = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    salary_max = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    salary_currency = models.CharField(max_length=3, blank=True)
    salary_period = models.CharField(max_length=10, blank=True, help_text="year, month, day or hour")
    salary_is_estimate = models.BooleanField(
        default=False, help_text="The provider predicted it; never used for a visa salary check."
    )
    content_hash = models.CharField(max_length=64)
    first_seen_at = models.DateTimeField()
    last_seen_at = models.DateTimeField()
    closed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ("-last_seen_at",)
        constraints = [
            models.UniqueConstraint(fields=["feed", "external_id"], name="one_posting_per_feed_id")
        ]
        indexes = [models.Index(fields=["closed_at", "last_seen_at"])]

    def __str__(self) -> str:
        return f"{self.title} — {self.company}"

    @property
    def is_open(self) -> bool:
        return self.closed_at is None


class IngestionRun(BaseModel):
    class Status(models.TextChoices):
        OK = "ok", "OK"
        FAILED = "failed", "Failed"

    feed = models.ForeignKey(Feed, on_delete=models.CASCADE, related_name="runs")
    status = models.CharField(max_length=8, choices=Status.choices)
    fetched = models.PositiveIntegerField(default=0)
    created_count = models.PositiveIntegerField(default=0)
    updated_count = models.PositiveIntegerField(default=0)
    closed_count = models.PositiveIntegerField(default=0)
    dropped = models.PositiveIntegerField(default=0, help_text="Items the adapter couldn't read.")
    error = models.CharField(max_length=500, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.feed} {self.status} at {self.created_at:%Y-%m-%d %H:%M}"
