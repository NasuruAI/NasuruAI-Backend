"""Quota and fulfilment races (docs/nasuru-ai/job-queue.md §6)."""

from decimal import Decimal

import pytest
from django.core.management import call_command
from django.db import transaction

from apps.billing import services
from apps.billing.models import Plan, Subscription, UsageCounter
from apps.candidates import services as candidate_services
from apps.payments.gateways.base import TransactionResult
from apps.payments.models import Payment
from apps.payments.services import mark_payment_successful

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def candidate(ai_user):
    call_command("seed_plans")
    return candidate_services.get_or_create_candidate(ai_user)


def test_ten_requests_with_one_unit_left_get_one_unit(candidate, run_concurrently):
    services.consume(candidate, "answer_pack", "a")
    services.consume(candidate, "answer_pack", "b")  # 2 of 3 used

    def request(i):
        try:
            with transaction.atomic():
                services.consume(candidate, "answer_pack", f"race-{i}")
            return "ok"
        except services.QuotaExceeded:
            return "exceeded"

    results, errors = run_concurrently(request, 10)
    assert errors == [None] * 10
    assert results.count("ok") == 1
    assert UsageCounter.objects.get(candidate=candidate).used == 3


def test_concurrent_webhooks_for_one_payment_create_one_subscription(candidate, run_concurrently):
    Plan.objects.filter(code="pro").update(price_amount=Decimal("2000.00"))
    payment = Payment.objects.create(
        reference=Payment.generate_reference(),
        gateway="mock",
        email="c@x.com",
        purpose="subscription",
        amount=Decimal("2000.00"),
        student=candidate.user.student_profile,
    )
    from apps.billing.models import SubscriptionOrder

    SubscriptionOrder.objects.create(candidate=candidate, plan=Plan.objects.get(code="pro"), payment=payment)

    def webhook(i):
        fresh = Payment.objects.get(pk=payment.pk)
        result = TransactionResult(
            reference=fresh.reference,
            gateway_reference="g",
            status="successful",
            amount=fresh.amount,
            currency="NGN",
        )
        with transaction.atomic():
            locked = Payment.objects.select_for_update().get(pk=payment.pk)
            mark_payment_successful(locked, result)

    results, errors = run_concurrently(webhook, 5)
    assert errors == [None] * 5
    assert Subscription.objects.filter(candidate=candidate).count() == 1
