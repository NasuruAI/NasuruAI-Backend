"""Subscriptions and quotas for Nasuru AI (PRD M0-5, M0-6).

Three rules carried over from the agency's payments engine:

* **A price lives in one place.** ``Plan.price_amount`` is what the gateway
  charges and what every page shows. A plan without a price can't be bought.
* **Only a verified payment grants anything.** A subscription starts when the
  payments engine confirms the payment (signature-verified webhook), never on
  the browser's return from checkout.
* **Quotas are enforced by the database.** A conditional UPDATE, plus a usage
  ledger keyed by the work being charged for, so neither a race nor a retry
  can overspend (docs/nasuru-ai/job-queue.md §6).
"""

from decimal import ROUND_HALF_UP, Decimal

from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel

#: Metered actions. ``None`` in a plan's limits means unlimited.
METERS = ("answer_pack", "cv", "coaching_session")
FEATURES = ("extension", "email_tracking", "priority_alerts")


class BillingPeriod(models.TextChoices):
    """How long one purchase of a paid tier lasts. The weekly price is the
    base an admin sets; the month and year are derived from it (Plan)."""

    WEEK = "week", "Weekly"
    MONTH = "month", "Monthly"
    YEAR = "year", "Yearly"


#: Days granted per billing period. A month is 30 days, a year 365 — the
#: durations the subscription runs for, not the pricing multiples.
PERIOD_DAYS: dict[str, int] = {
    BillingPeriod.WEEK: 7,
    BillingPeriod.MONTH: 30,
    BillingPeriod.YEAR: 365,
}


class Plan(BaseModel):
    class Period(models.TextChoices):
        FREE = "free", "Free"
        MONTH = "month", "Monthly"
        PASS = "pass", "Fixed-length pass"

    code = models.SlugField(max_length=32, unique=True)
    name = models.CharField(max_length=80)
    tagline = models.CharField(max_length=200, blank=True)
    price_amount = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Legacy single price. New tiers price from weekly_price below; leave blank.",
    )
    # Admin-set pricing (M0-5). A tier's weekly price is the base; the monthly
    # and yearly prices are derived from it with the discounts below, so an
    # admin changes one number and the whole ladder moves. All editable in
    # admin and at /staff/plans/.
    weekly_price = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Base weekly price. Monthly and yearly are derived from this. Blank: not for sale.",
    )
    weeks_per_month = models.PositiveSmallIntegerField(
        default=4, help_text="Weekly prices in an undiscounted month (usually 4)."
    )
    monthly_discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Percent off (weekly × weeks_per_month) for a monthly plan.",
    )
    yearly_discount_percent = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=Decimal("0"),
        help_text="Percent off (monthly × 12) for a yearly plan.",
    )
    currency = models.CharField(max_length=3, default="NGN")
    period = models.CharField(max_length=8, choices=Period.choices)
    duration_days = models.PositiveSmallIntegerField(default=30)
    auto_renew = models.BooleanField(
        default=True, help_text="Passes never renew: the button says so (principles J1)."
    )
    limits = models.JSONField(
        default=dict, help_text='Per meter per month, e.g. {"answer_pack": 3}; null = unlimited.'
    )
    features = models.JSONField(default=list, help_text='e.g. ["extension"].')
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("display_order",)
        constraints = [
            models.CheckConstraint(
                condition=Q(price_amount__isnull=True) | Q(price_amount__gt=0), name="plan_price_positive"
            ),
            models.CheckConstraint(
                condition=Q(weekly_price__isnull=True) | Q(weekly_price__gt=0),
                name="plan_weekly_price_positive",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    @property
    def is_purchasable(self) -> bool:
        return self.is_active and self.period != self.Period.FREE and self.weekly_price is not None

    @staticmethod
    def _naira(amount: Decimal) -> Decimal:
        """Round to a whole naira — prices on the page are never kobo."""
        return amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)

    @property
    def monthly_full_price(self) -> Decimal | None:
        """What a month costs at the straight weekly multiple, before discount."""
        if self.weekly_price is None:
            return None
        return self._naira(self.weekly_price * self.weeks_per_month)

    @property
    def monthly_price(self) -> Decimal | None:
        full = self.monthly_full_price
        if full is None:
            return None
        return self._naira(full * (Decimal("1") - self.monthly_discount_percent / Decimal("100")))

    @property
    def yearly_full_price(self) -> Decimal | None:
        """What a year costs at twelve discounted months, before the yearly discount."""
        monthly = self.monthly_price
        if monthly is None:
            return None
        return self._naira(monthly * 12)

    @property
    def yearly_price(self) -> Decimal | None:
        full = self.yearly_full_price
        if full is None:
            return None
        return self._naira(full * (Decimal("1") - self.yearly_discount_percent / Decimal("100")))

    def price_for(self, period: str) -> Decimal | None:
        """The charge for one purchase of ``period`` (BillingPeriod)."""
        if period == BillingPeriod.WEEK:
            return self.weekly_price
        if period == BillingPeriod.MONTH:
            return self.monthly_price
        if period == BillingPeriod.YEAR:
            return self.yearly_price
        return None

    def limit(self, meter: str):
        """The monthly limit for ``meter``: an int, or None for unlimited."""
        return self.limits.get(meter, 0)


class SubscriptionOrder(BaseModel):
    """A checkout for a plan. Fulfilled exactly once, by the payment's success."""

    class Status(models.TextChoices):
        PENDING = "pending", "Awaiting payment"
        FULFILLED = "fulfilled", "Fulfilled"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="subscription_orders"
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="+")
    payment = models.OneToOneField(
        "payments.Payment", on_delete=models.PROTECT, related_name="subscription_order"
    )
    billing_period = models.CharField(
        max_length=8, choices=BillingPeriod.choices, default=BillingPeriod.MONTH
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)
    fulfilled_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:
        return f"{self.plan} for {self.candidate_id} [{self.status}]"


class Subscription(BaseModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        ENDED = "ended", "Ended"
        CANCELLED = "cancelled", "Cancelled"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="subscriptions"
    )
    plan = models.ForeignKey(Plan, on_delete=models.PROTECT, related_name="subscriptions")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    auto_renew = models.BooleanField(default=False)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    last_order = models.ForeignKey(
        SubscriptionOrder, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ("-starts_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["candidate"], condition=Q(status="active"), name="one_active_subscription"
            ),
            models.CheckConstraint(
                condition=Q(ends_at__gt=models.F("starts_at")), name="subscription_has_length"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.plan} until {self.ends_at:%d %b %Y}"


class UsageCounter(models.Model):
    """How much of each meter a candidate has used in a period (a month)."""

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="usage_counters"
    )
    meter = models.CharField(max_length=32)
    period = models.CharField(max_length=7, help_text="YYYY-MM in Lagos time.")
    used = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["candidate", "meter", "period"], name="one_counter_per_period")
        ]

    def __str__(self) -> str:
        return f"{self.meter} {self.period}: {self.used}"


class UsageLedger(models.Model):
    """One row per charged piece of work. The key (a task id, a request's
    idempotency key) makes a charge happen once however often it's retried."""

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="usage_ledger"
    )
    meter = models.CharField(max_length=32)
    period = models.CharField(max_length=7)
    key = models.CharField(max_length=160)
    refunded = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["meter", "key"], name="one_charge_per_key")]

    def __str__(self) -> str:
        return f"{self.meter} {self.key}{' (refunded)' if self.refunded else ''}"
