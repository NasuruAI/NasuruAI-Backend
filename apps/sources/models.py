"""Where every fact comes from, and how recently anyone checked it.

Nasuru AI's first principle is "evidence on the surface" (docs/nasuru-ai/ui/
principles.md A1, A5): every threshold, fee, deadline and rate a candidate sees
carries a source link and a checked-on date, and a fact past its re-check date
is shown as stale and cannot drive an "Eligible" result.

This app owns that machinery:

* :class:`Source` — an official page, dataset or feed we rely on, watched daily
  for changes.
* :class:`SourcedModel` — the abstract base every candidate-facing fact inherits.
  It adds ``source``, ``verified_at`` and ``recheck_after``, and a single
  definition of "stale" used by the API, the rules engine and the dashboard.
* :class:`ReviewItem` — a detected change or a failing source, waiting for a
  researcher. The SLA is 48 hours.
* :class:`FreshnessLog` — append-only history of every verification.
"""

from datetime import timedelta

from django.conf import settings
from django.core.validators import RegexValidator
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.models import BaseModel, TimeStampedModel

REVIEW_SLA = timedelta(hours=48)


class Source(BaseModel):
    class Kind(models.TextChoices):
        OFFICIAL_PAGE = "official_page", "Official guidance page"
        OPEN_DATA = "open_data", "Open dataset"
        API = "api", "API"
        REGISTRY = "registry", "Public register"
        ATS_BOARD = "ats_board", "Employer job board"
        INSTITUTION_SITE = "institution_site", "University or institution site"
        LICENSED_FEED = "licensed_feed", "Licensed data feed"
        MANUAL = "manual", "Manually maintained"

    class Status(models.TextChoices):
        NEW = "new", "Not fetched yet"
        OK = "ok", "Unchanged"
        CHANGED = "changed", "Changed, awaiting review"
        FAILING = "failing", "Fetch failing"
        BLOCKED = "blocked", "Blocked by robots.txt"

    name = models.CharField(max_length=200)
    url = models.URLField(max_length=1000, unique=True)
    publisher = models.CharField(max_length=200, blank=True, help_text="e.g. UK Home Office, IRCC.")
    country = models.CharField(
        max_length=2, blank=True, db_index=True, help_text="ISO 3166-1 alpha-2; blank for international."
    )
    kind = models.CharField(max_length=24, choices=Kind.choices, default=Kind.OFFICIAL_PAGE)
    licence = models.CharField(max_length=200, blank=True, help_text="e.g. Open Government Licence v3.0.")
    is_active = models.BooleanField(default=True)
    watch = models.BooleanField(default=True, help_text="Include in the daily change-watch.")
    watch_interval_hours = models.PositiveIntegerField(default=24)
    freshness_days = models.PositiveIntegerField(
        default=30, help_text="How long a fact from this source stays fresh after it is verified."
    )

    status = models.CharField(max_length=12, choices=Status.choices, default=Status.NEW, db_index=True)
    content_hash = models.CharField(max_length=64, blank=True)
    normalized_text = models.TextField(blank=True, help_text="The latest fetched content, normalised.")
    etag = models.CharField(max_length=256, blank=True)
    last_modified_header = models.CharField(max_length=64, blank=True)
    last_fetched_at = models.DateTimeField(null=True, blank=True)
    last_changed_at = models.DateTimeField(null=True, blank=True)
    last_verified_at = models.DateTimeField(null=True, blank=True)
    consecutive_failures = models.PositiveSmallIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("country", "name")

    def __str__(self) -> str:
        return self.name

    @property
    def is_stale(self) -> bool:
        if self.last_verified_at is None:
            return True
        return self.last_verified_at + timedelta(days=self.freshness_days) < timezone.now()


class SourcedQuerySet(models.QuerySet):
    def stale(self):
        return self.filter(recheck_after__lt=timezone.now())

    def fresh(self):
        return self.filter(recheck_after__gte=timezone.now())


class SourcedModel(models.Model):
    """Base for every fact a candidate can see.

    ``recheck_after`` is stored rather than computed so "stale" is one indexed
    comparison, the same everywhere. It is derived from the source's
    ``freshness_days`` whenever ``verified_at`` is set through
    :meth:`mark_verified` or on first save.
    """

    source = models.ForeignKey(Source, on_delete=models.PROTECT, related_name="%(app_label)s_%(class)s_facts")
    verified_at = models.DateTimeField(default=timezone.now)
    recheck_after = models.DateTimeField(db_index=True, blank=True)

    objects = SourcedQuerySet.as_manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.recheck_after is None:
            self.recheck_after = self.verified_at + timedelta(days=self.source.freshness_days)
        super().save(*args, **kwargs)

    @property
    def is_stale(self) -> bool:
        return self.recheck_after < timezone.now()

    def mark_verified(self, when=None) -> None:
        self.verified_at = when or timezone.now()
        self.recheck_after = self.verified_at + timedelta(days=self.source.freshness_days)

    def provenance(self) -> dict:
        """What every SourceLine renders (design-system.md §8.2)."""
        return {
            "source_name": self.source.name,
            "source_url": self.source.url,
            "publisher": self.source.publisher,
            "verified_at": self.verified_at,
            "recheck_after": self.recheck_after,
            "is_stale": self.is_stale,
        }


class ReviewItem(BaseModel):
    """Work for a researcher: a source changed, or can no longer be fetched."""

    class Kind(models.TextChoices):
        CONTENT_CHANGED = "content_changed", "Content changed"
        FETCH_FAILING = "fetch_failing", "Fetch failing"
        ROBOTS_BLOCKED = "robots_blocked", "Blocked by robots.txt"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        NO_CHANGE_NEEDED = "no_change_needed", "Reviewed: no rule change needed"
        CHANGE_DRAFTED = "change_drafted", "Reviewed: rule change drafted"
        DISMISSED = "dismissed", "Dismissed"

    source = models.ForeignKey(Source, on_delete=models.CASCADE, related_name="review_items")
    kind = models.CharField(max_length=20, choices=Kind.choices)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN, db_index=True)
    baseline_text = models.TextField(blank=True, help_text="Content as last reviewed, for the diff.")
    old_hash = models.CharField(max_length=64, blank=True)
    new_hash = models.CharField(max_length=64, blank=True)
    diff = models.TextField(blank=True)
    detail = models.CharField(max_length=500, blank=True)
    detected_at = models.DateTimeField(default=timezone.now)
    due_at = models.DateTimeField()
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_note = models.TextField(blank=True)

    class Meta:
        ordering = ("due_at",)
        constraints = [
            # One open item per source and kind: a page that changes three times
            # before anyone looks is one item with the latest diff, not three.
            models.UniqueConstraint(
                fields=["source", "kind"],
                condition=Q(status="open"),
                name="one_open_review_item_per_source_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.source}"

    def save(self, *args, **kwargs):
        if self.due_at is None:
            self.due_at = self.detected_at + REVIEW_SLA
        super().save(*args, **kwargs)

    @property
    def is_overdue(self) -> bool:
        return self.status == self.Status.OPEN and self.due_at < timezone.now()


class FreshnessLog(TimeStampedModel):
    """Append-only: who confirmed what, when, and how."""

    class Action(models.TextChoices):
        BASELINE = "baseline", "First fetch recorded"
        UNCHANGED = "unchanged", "Automated check: source unchanged"
        CHANGE_DETECTED = "change_detected", "Automated check: change detected"
        RESEARCHER_VERIFIED = "researcher_verified", "Verified by a researcher"
        IMPORTED = "imported", "Imported from the source"

    source = models.ForeignKey(Source, on_delete=models.CASCADE, related_name="freshness_log")
    action = models.CharField(max_length=24, choices=Action.choices)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    facts_reverified = models.PositiveIntegerField(default=0)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [models.Index(fields=["source", "-created_at"])]

    def __str__(self) -> str:
        return f"{self.source} {self.action} {self.created_at:%Y-%m-%d}"


class Fact(SourcedModel, BaseModel):
    """A sourced reference value that isn't a rule: a visa fee, a blocked-account
    amount, a test fee. Keyed so code can ask for ``uk.visa_fee.skilled_worker``.
    """

    key = models.CharField(
        max_length=120,
        unique=True,
        validators=[
            RegexValidator(
                r"^[a-z0-9]+(?:[._-][a-z0-9]+)*$",
                "Lowercase words joined by dots, e.g. de.blocked_account.monthly.",
            )
        ],
        help_text="Dotted key, e.g. de.blocked_account.monthly.",
    )
    label = models.CharField(max_length=200)
    country = models.CharField(max_length=2, blank=True, db_index=True)
    value = models.JSONField(help_text="A number, string or small object.")
    unit = models.CharField(max_length=16, blank=True, help_text="Currency code or unit, e.g. EUR, months.")
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("key",)

    def __str__(self) -> str:
        return f"{self.key} = {self.value} {self.unit}".strip()


class FxRate(SourcedModel, BaseModel):
    """What one unit of ``base`` costs in ``quote`` (almost always NGN).

    ``kind`` matters in Nigeria: the rate a naira card is charged abroad is not
    the official rate, and the one people should plan with is the card rate.
    """

    class Kind(models.TextChoices):
        CARD = "card", "Bank card rate"
        OFFICIAL = "official", "Official rate"
        MARKET = "market", "Market rate"

    base = models.CharField(max_length=3)
    quote = models.CharField(max_length=3, default="NGN")
    kind = models.CharField(max_length=10, choices=Kind.choices, default=Kind.CARD)
    rate = models.DecimalField(max_digits=20, decimal_places=6)
    as_of = models.DateField()

    class Meta:
        ordering = ("-as_of",)
        constraints = [
            models.UniqueConstraint(fields=["base", "quote", "kind", "as_of"], name="one_fx_rate_per_day"),
            models.CheckConstraint(condition=Q(rate__gt=0), name="fx_rate_positive"),
        ]

    def __str__(self) -> str:
        return f"1 {self.base} = {self.rate} {self.quote} ({self.kind}, {self.as_of})"
