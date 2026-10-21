"""apps.billing — plans, checkout through the payments engine, fulfilment, quotas."""

from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import call_command
from django.utils import timezone
from rest_framework.test import APIClient

from apps.billing import services
from apps.billing.models import Plan, Subscription, SubscriptionOrder, UsageCounter
from apps.candidates import services as candidate_services
from apps.payments.gateways.base import TransactionResult
from apps.payments.models import Gateway, Payment, PaymentGatewayConfig
from apps.payments.services import mark_payment_successful

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def plans(db):
    call_command("seed_plans")
    # Deterministic test prices: weekly × 4 weeks, no discount, so a month is a
    # round number (plus 1000, pro 2000) and the existing monthly assertions hold.
    Plan.objects.filter(code="plus").update(
        weekly_price=Decimal("250.00"), monthly_discount_percent=0, yearly_discount_percent=0
    )
    Plan.objects.filter(code="pro").update(
        weekly_price=Decimal("500.00"), monthly_discount_percent=0, yearly_discount_percent=0
    )


@pytest.fixture
def gateway(settings, db):
    settings.DEBUG = True
    settings.ENVIRONMENT = "local"
    settings.PAYMENTS_MOCK_MODE = True
    PaymentGatewayConfig.objects.filter(currency="NGN").update(is_active=False)
    return PaymentGatewayConfig.objects.create(
        gateway=Gateway.MOCK, currency="NGN", is_active=True, is_test_mode=True
    )


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


def pay(payment: Payment):
    """What a verified webhook does: the only way anything is granted."""
    result = TransactionResult(
        reference=payment.reference,
        gateway_reference="g1",
        status="successful",
        amount=payment.amount,
        currency=payment.currency,
    )
    return mark_payment_successful(payment, result)


def buy(candidate, code):
    order, _ = services.start_checkout(candidate, code)
    pay(order.payment)
    return order


# --- Plans ---------------------------------------------------------------------------------


def test_seeding_sets_sample_prices_once_and_keeps_admin_edits(db):
    call_command("seed_plans")
    # Sample weekly prices are seeded for the paid tiers, so they're buyable.
    plus = Plan.objects.get(code="plus")
    assert plus.weekly_price is not None and plus.is_purchasable
    assert Plan.objects.get(code="free").is_purchasable is False
    # Re-running never clobbers a price an admin has changed.
    Plan.objects.filter(code="plus").update(weekly_price=Decimal("999.00"))
    call_command("seed_plans")
    assert Plan.objects.get(code="plus").weekly_price == Decimal("999.00")


def test_an_unpriced_plan_cannot_be_bought(candidate, gateway, db):
    call_command("seed_plans")
    Plan.objects.filter(code="plus").update(weekly_price=None)  # admin pulled it from sale
    with pytest.raises(services.NotForSale):
        services.start_checkout(candidate, "plus")
    with pytest.raises(services.NotForSale):
        services.start_checkout(candidate, "free")


def test_without_a_subscription_the_free_allowance_applies(candidate, plans):
    ent = services.entitlements(candidate)
    assert ent["plan"]["code"] == "free"
    assert ent["meters"]["answer_pack"] == {"limit": 3, "used": 0, "remaining": 3}
    assert ent["features"]["extension"] is False


def test_with_no_free_plan_row_the_free_tier_fails_closed(candidate, db):
    with pytest.raises(services.QuotaExceeded):
        services.consume(candidate, "answer_pack", "k1")


# --- Checkout and fulfilment -------------------------------------------------------------------


def test_checkout_charges_the_plan_price_and_grants_nothing_yet(candidate, plans, gateway):
    order, url = services.start_checkout(candidate, "plus")
    assert url
    assert (order.payment.amount, order.payment.purpose) == (Decimal("1000.00"), "subscription")
    assert services.entitlements(candidate)["plan"]["code"] == "free"  # not until it's confirmed


def test_a_confirmed_payment_starts_the_subscription_exactly_once(candidate, plans, gateway):
    order, _ = services.start_checkout(candidate, "pro")
    pay(order.payment)
    pay(order.payment)  # a repeated webhook
    services.fulfil(order.payment)  # and a stray direct call
    subscription = Subscription.objects.get(candidate=candidate)
    assert subscription.plan.code == "pro"
    assert timedelta(days=29) < subscription.ends_at - subscription.starts_at <= timedelta(days=30)
    assert SubscriptionOrder.objects.get().status == "fulfilled"
    ent = services.entitlements(candidate)
    assert ent["features"]["extension"] is True
    assert ent["meters"]["coaching_session"]["limit"] == 10


def test_opening_two_different_checkouts_never_mixes_prices(candidate, plans, gateway):
    plus, _ = services.start_checkout(candidate, "plus")
    pro, _ = services.start_checkout(candidate, "pro")
    assert plus.payment_id != pro.payment_id
    again, _ = services.start_checkout(candidate, "plus")
    assert again.payment_id == plus.payment_id  # the pending attempt at that price is reused


def test_buying_the_same_plan_again_extends_it(candidate, plans, gateway):
    buy(candidate, "plus")
    first_end = Subscription.objects.get(candidate=candidate).ends_at
    Payment.objects.filter(status="pending").delete()
    buy(candidate, "plus")
    subscription = Subscription.objects.get(candidate=candidate)
    assert subscription.ends_at - first_end == timedelta(days=30)


def test_upgrading_credits_the_unused_days_of_the_old_plan(candidate, plans, gateway):
    buy(candidate, "plus")  # price 1000, 30 days
    buy(candidate, "pro")  # price 2000: ~30 unused Plus days are worth ~15 Pro days
    active = Subscription.objects.get(candidate=candidate, status="active")
    assert active.plan.code == "pro"
    length = active.ends_at - active.starts_at
    assert timedelta(days=44) < length <= timedelta(days=45)
    assert Subscription.objects.filter(candidate=candidate, status="ended").count() == 1


def test_a_yearly_purchase_lasts_a_year(candidate, plans, gateway):
    order, _ = services.start_checkout(candidate, "pro", billing_period="year")
    # A year of Pro is twelve discounted months (here, no discount): 2000 × 12.
    assert order.payment.amount == Decimal("24000.00")
    pay(order.payment)
    subscription = Subscription.objects.get(candidate=candidate)
    assert timedelta(days=364) < subscription.ends_at - subscription.starts_at <= timedelta(days=365)


def test_a_weekly_purchase_charges_the_weekly_price(candidate, plans, gateway):
    order, _ = services.start_checkout(candidate, "plus", billing_period="week")
    assert order.payment.amount == Decimal("250.00")
    pay(order.payment)
    subscription = Subscription.objects.get(candidate=candidate)
    assert timedelta(days=6) < subscription.ends_at - subscription.starts_at <= timedelta(days=7)


def test_cancelling_keeps_access_to_the_end_of_the_paid_period(candidate, plans, gateway):
    buy(candidate, "plus")
    services.cancel(candidate)
    subscription = Subscription.objects.get(candidate=candidate)
    assert subscription.auto_renew is False and subscription.cancelled_at
    assert services.entitlements(candidate)["plan"]["code"] == "plus"


def test_ended_subscriptions_fall_back_to_free(candidate, plans, gateway):
    buy(candidate, "plus")
    Subscription.objects.update(  # a subscription that ran its course last month
        starts_at=timezone.now() - timedelta(days=31), ends_at=timezone.now() - timedelta(minutes=1)
    )
    assert services.entitlements(candidate)["plan"]["code"] == "free"
    assert services.expire_ended() == 1


def test_access_fee_payments_do_not_create_subscriptions(candidate, plans, gateway, access_fee):
    payment = Payment.objects.create(
        reference=Payment.generate_reference(),
        gateway="mock",
        email="x@x.com",
        purpose="access_fee",
        amount=access_fee.access_fee_amount,
        student=candidate.user.student_profile,
    )
    pay(payment)
    assert not Subscription.objects.exists()


# --- Quotas ---------------------------------------------------------------------------------------


def test_consume_counts_up_to_the_limit(candidate, plans):
    for i in range(3):
        assert services.consume(candidate, "answer_pack", f"task-{i}") == i + 1
    with pytest.raises(services.QuotaExceeded) as info:
        services.consume(candidate, "answer_pack", "task-3")
    assert (info.value.limit, info.value.used) == (3, 3)
    assert UsageCounter.objects.get().used == 3


def test_a_retried_task_is_charged_once(candidate, plans):
    services.consume(candidate, "answer_pack", "task-1")
    services.consume(candidate, "answer_pack", "task-1")
    assert UsageCounter.objects.get().used == 1


def test_a_refund_gives_the_unit_back_once(candidate, plans):
    services.consume(candidate, "answer_pack", "task-1")
    assert services.refund("answer_pack", "task-1") is True
    assert services.refund("answer_pack", "task-1") is False
    assert UsageCounter.objects.get().used == 0


def test_unlimited_meters_still_count(candidate, plans, gateway):
    buy(candidate, "plus")
    for i in range(50):
        services.consume(candidate, "answer_pack", f"t{i}")
    assert services.entitlements(candidate)["meters"]["answer_pack"] == {
        "limit": None,
        "used": 50,
        "remaining": None,
    }


def test_features_are_checked(candidate, plans, gateway):
    with pytest.raises(services.FeatureNotIncluded):
        services.require_feature(candidate, "extension")
    buy(candidate, "pro")
    services.require_feature(candidate, "extension")


# --- API ----------------------------------------------------------------------------------------


def test_the_pricing_page_reads_the_plan_rows(plans):
    rows = {plan["code"]: plan for plan in APIClient().get(f"{BASE}/plans/").json()}
    # The weekly base and the derived monthly price both come through.
    assert rows["plus"]["weekly_price"] == "250.00"
    assert rows["plus"]["monthly_price"] == "1000.00"
    assert rows["pro"]["yearly_price"] == "24000.00"
    assert rows["free"]["purchasable"] is False


def test_subscription_api(ai_client, candidate, plans, gateway):
    assert ai_client.get(f"{BASE}/me/subscription/").json()["plan"]["code"] == "free"
    started = ai_client.post(f"{BASE}/me/subscription/checkout/", {"plan": "pro"}, format="json")
    assert started.status_code == 201
    assert started.json()["checkout_url"]
    bad = ai_client.post(f"{BASE}/me/subscription/checkout/", {"plan": "free"}, format="json")
    assert (bad.status_code, bad.json()["code"]) == (400, "not_for_sale")
    assert ai_client.post(f"{BASE}/me/subscription/cancel/").status_code == 404

    pay(Payment.objects.get(reference=started.json()["reference"]))
    assert ai_client.get(f"{BASE}/me/subscription/").json()["plan"]["code"] == "pro"
    assert ai_client.post(f"{BASE}/me/subscription/cancel/").json()["subscription"]["cancelled"] is True


def test_no_gateway_is_a_clear_error(ai_client, candidate, plans):
    PaymentGatewayConfig.objects.update(is_active=False)
    response = ai_client.post(f"{BASE}/me/subscription/checkout/", {"plan": "plus"}, format="json")
    assert (response.status_code, response.json()["code"]) == (400, "payment_unavailable")


def test_prices_are_managed_by_whoever_holds_the_gateway_keys(ai_client, make_staff, plans):
    researcher = APIClient()
    researcher.force_authenticate(make_staff("r@nasuru.com", can_research=True))
    assert researcher.get(f"{BASE}/staff/plans/").status_code == 403
    finance = APIClient()
    finance.force_authenticate(make_staff("f@nasuru.com", can_manage_payment_config=True))
    plus = Plan.objects.get(code="plus")
    assert (
        finance.patch(
            f"{BASE}/staff/plans/{plus.pk}/",
            {"weekly_price": "1500.00", "monthly_discount_percent": "10"},
            format="json",
        ).status_code
        == 200
    )
    plus.refresh_from_db()
    assert plus.weekly_price == Decimal("1500.00")
    assert plus.monthly_price == Decimal("5400.00")  # 1500 × 4 − 10%
