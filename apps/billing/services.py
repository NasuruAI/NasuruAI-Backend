"""Plans, checkout, fulfilment and quotas."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.core import audit

from .models import (
    FEATURES,
    METERS,
    PERIOD_DAYS,
    BillingPeriod,
    Plan,
    Subscription,
    SubscriptionOrder,
    UsageCounter,
    UsageLedger,
)

FREE_PLAN = "free"


class BillingError(Exception):
    code = "billing_error"


class NotForSale(BillingError):
    code = "not_for_sale"


class QuotaExceeded(BillingError):
    code = "quota_exceeded"

    def __init__(self, meter: str, limit: int, used: int):
        super().__init__(f"You've used {used} of {limit} this month.")
        self.meter, self.limit, self.used = meter, limit, used


class FeatureNotIncluded(BillingError):
    code = "feature_not_included"


# ---------------------------------------------------------------------------
# What the candidate has
# ---------------------------------------------------------------------------


def current_period(now=None) -> str:
    return timezone.localtime(now or timezone.now()).strftime("%Y-%m")


def active_subscription(candidate) -> Subscription | None:
    return (
        Subscription.objects.select_related("plan")
        .filter(candidate=candidate, status=Subscription.Status.ACTIVE, ends_at__gt=timezone.now())
        .first()
    )


def free_plan() -> Plan:
    plan = Plan.objects.filter(code=FREE_PLAN).first()
    # Without a free plan row, the free tier has no metered allowance at all:
    # fail closed rather than open.
    return plan or Plan(code=FREE_PLAN, name="Free", period=Plan.Period.FREE, limits={}, features=[])


def current_plan(candidate) -> Plan:
    subscription = active_subscription(candidate)
    return subscription.plan if subscription else free_plan()


def entitlements(candidate) -> dict:
    subscription = active_subscription(candidate)
    plan = subscription.plan if subscription else free_plan()
    period = current_period()
    used = dict(UsageCounter.objects.filter(candidate=candidate, period=period).values_list("meter", "used"))
    meters = {}
    for meter in METERS:
        limit = plan.limit(meter)
        count = used.get(meter, 0)
        meters[meter] = {
            "limit": limit,
            "used": count,
            "remaining": None if limit is None else max(0, limit - count),
        }
    return {
        "plan": {"code": plan.code, "name": plan.name},
        "subscription": None
        if subscription is None
        else {
            "id": str(subscription.pk),
            "starts_at": subscription.starts_at,
            "ends_at": subscription.ends_at,
            "auto_renew": subscription.auto_renew,
            "cancelled": subscription.cancelled_at is not None,
        },
        "period": period,
        "meters": meters,
        "features": {feature: feature in plan.features for feature in FEATURES},
    }


def require_feature(candidate, feature: str) -> None:
    if feature not in current_plan(candidate).features:
        raise FeatureNotIncluded(f"{feature.replace('_', ' ').capitalize()} is part of a paid plan.")


# ---------------------------------------------------------------------------
# Quotas: exactly once, never over the limit
# ---------------------------------------------------------------------------


def consume(candidate, meter: str, key: str) -> int:
    """Charge one unit of ``meter`` for the work identified by ``key``.

    Idempotent per (meter, key): a retried task passes its own id and is never
    charged twice. Under the limit check, a conditional UPDATE is the only
    thing that can raise the count, so ten concurrent requests with one unit
    left produce exactly one success. Returns the count used after charging.
    """
    if meter not in METERS:
        raise ValueError(f"Unknown meter {meter!r}.")
    period = current_period()
    limit = current_plan(candidate).limit(meter)
    with transaction.atomic():
        ledger, created = UsageLedger.objects.get_or_create(
            meter=meter, key=key[:160], defaults={"candidate": candidate, "period": period}
        )
        if not created and not ledger.refunded:
            return (
                UsageCounter.objects.filter(candidate=candidate, meter=meter, period=ledger.period)
                .values_list("used", flat=True)
                .first()
                or 0
            )
        if not created:  # refunded earlier, now genuinely re-run: charge again
            UsageLedger.objects.filter(pk=ledger.pk).update(refunded=False, period=period)

        UsageCounter.objects.bulk_create(
            [UsageCounter(candidate=candidate, meter=meter, period=period)], ignore_conflicts=True
        )
        counters = UsageCounter.objects.filter(candidate=candidate, meter=meter, period=period)
        if limit is not None:
            counters = counters.filter(used__lt=limit)
        if not counters.update(used=F("used") + 1):
            used = (
                UsageCounter.objects.filter(candidate=candidate, meter=meter, period=period)
                .values_list("used", flat=True)
                .first()
                or 0
            )
            raise QuotaExceeded(meter, limit, used)  # rolls back the ledger row with it
        return UsageCounter.objects.get(candidate=candidate, meter=meter, period=period).used


def refund(meter: str, key: str) -> bool:
    """Give a unit back when the charged work failed for good. Once only."""
    with transaction.atomic():
        ledger = (
            UsageLedger.objects.select_for_update().filter(meter=meter, key=key[:160], refunded=False).first()
        )
        if ledger is None:
            return False
        ledger.refunded = True
        ledger.save(update_fields=["refunded"])
        UsageCounter.objects.filter(
            candidate_id=ledger.candidate_id, meter=meter, period=ledger.period, used__gt=0
        ).update(used=F("used") - 1)
    return True


# ---------------------------------------------------------------------------
# Buying
# ---------------------------------------------------------------------------


def purchasable_plans():
    return Plan.objects.filter(is_active=True).order_by("display_order")


def start_checkout(
    candidate,
    plan_code: str,
    *,
    billing_period: str = BillingPeriod.MONTH,
    gateway: str | None = None,
    callback_url: str | None = None,
    ip_address: str | None = None,
) -> tuple[SubscriptionOrder, str]:
    """Start a payment through the agency's payments engine.

    The amount comes from the plan row for the chosen period, server-side,
    never from the client. Nothing is granted here; the payment's confirmed
    success does that.
    """
    from apps.payments.models import Payment
    from apps.payments.services import initiate_payment

    plan = Plan.objects.filter(code=plan_code, is_active=True).first()
    if plan is None or not plan.is_purchasable:
        raise NotForSale("That plan isn't for sale right now.")
    if billing_period not in BillingPeriod.values:
        raise NotForSale("That billing period isn't available.")
    amount = plan.price_for(billing_period)
    if amount is None:
        raise NotForSale("That billing period isn't priced yet.")
    student = candidate.user.student_profile
    payment, url = initiate_payment(
        student=student,
        purpose=Payment.Purpose.SUBSCRIPTION,
        amount=amount,
        currency=plan.currency,
        gateway=gateway,
        callback_url=callback_url,
        ip_address=ip_address,
    )
    order, _ = SubscriptionOrder.objects.update_or_create(
        payment=payment,
        defaults={"candidate": candidate, "plan": plan, "billing_period": billing_period},
    )
    return order, url


def fulfil(payment) -> Subscription | None:
    """Turn a confirmed payment into a subscription. Runs inside the payment's
    success transaction; idempotent (a second call finds the order fulfilled).

    * Same plan still running: extend it.
    * Different plan: switch now, crediting the unused days of the old plan
      at its price, so an upgrade never costs a candidate what they paid for.
    """
    order = (
        SubscriptionOrder.objects.select_for_update()
        .select_related("plan", "candidate")
        .filter(payment=payment)
        .first()
    )
    if order is None or order.status == SubscriptionOrder.Status.FULFILLED:
        return None
    plan, candidate, now = order.plan, order.candidate, timezone.now()
    length = timedelta(days=PERIOD_DAYS.get(order.billing_period, plan.duration_days))

    current = (
        Subscription.objects.select_for_update()
        .filter(candidate=candidate, status=Subscription.Status.ACTIVE)
        .first()
    )
    if current is not None and current.ends_at > now and current.plan_id == plan.pk:
        current.ends_at += length
        current.auto_renew = plan.auto_renew
        current.last_order = order
        current.save(update_fields=["ends_at", "auto_renew", "last_order", "updated_at"])
        subscription = current
    else:
        credit = timedelta(0)
        if current is not None:
            # Credit the unused time of the old plan against the new one, valued
            # by what was actually charged for each (the orders' payments), so an
            # upgrade never wastes what the candidate already paid.
            old_order = current.last_order
            old_amount = old_order.payment.amount if old_order else None
            new_amount = order.payment.amount
            if current.ends_at > now and old_amount and new_amount:
                remaining = current.ends_at - now
                credit = remaining * float(Decimal(old_amount) / Decimal(new_amount))
            current.status = Subscription.Status.ENDED
            # End it now (or when it already ended), but never at or before its
            # start: the table forbids a zero-length subscription.
            current.ends_at = max(min(current.ends_at, now), current.starts_at + timedelta(seconds=1))
            current.save(update_fields=["status", "ends_at", "updated_at"])
        subscription = Subscription.objects.create(
            candidate=candidate,
            plan=plan,
            starts_at=now,
            ends_at=now + length + credit,
            auto_renew=plan.auto_renew,
            last_order=order,
        )

    order.status = SubscriptionOrder.Status.FULFILLED
    order.fulfilled_at = now
    order.save(update_fields=["status", "fulfilled_at", "updated_at"])
    audit.record(
        "update",
        target=subscription,
        actor=None,
        target_label=f"{plan.name} for {candidate.user}",
        metadata={"payment_reference": payment.reference, "ends_at": subscription.ends_at.isoformat()},
    )
    return subscription


def cancel(candidate) -> Subscription | None:
    """Stop renewal. Access continues to the end of what was paid for;
    cancelling is as easy as subscribing (principles J1)."""
    subscription = active_subscription(candidate)
    if subscription is None:
        return None
    Subscription.objects.filter(pk=subscription.pk).update(auto_renew=False, cancelled_at=timezone.now())
    subscription.refresh_from_db()
    return subscription


def expire_ended() -> int:
    """Close subscriptions whose paid period has passed (daily beat task)."""
    return Subscription.objects.filter(status=Subscription.Status.ACTIVE, ends_at__lte=timezone.now()).update(
        status=Subscription.Status.ENDED
    )


def ending_between(start, end):
    """Subscriptions ending in a window: the 7-day renewal reminder (B15) reads this."""
    return Subscription.objects.select_related("plan", "candidate__user").filter(
        status=Subscription.Status.ACTIVE, ends_at__gte=start, ends_at__lt=end
    )
