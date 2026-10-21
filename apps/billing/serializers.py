"""Serializers for the billing API (apps.billing.views)."""

from __future__ import annotations

from rest_framework import serializers

from .models import FEATURES, METERS, BillingPeriod, Plan


def _price_field() -> serializers.DecimalField:
    """A read-only derived price (whole-naira decimals, from Plan properties)."""
    return serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)


class PlanSerializer(serializers.ModelSerializer):
    """The pricing page's view of a tier: the weekly base and the derived
    monthly/yearly prices, each with the full (pre-discount) figure so the page
    can show what you save."""

    purchasable = serializers.BooleanField(source="is_purchasable", read_only=True)
    weekly_price = _price_field()
    monthly_price = _price_field()
    monthly_full_price = _price_field()
    yearly_price = _price_field()
    yearly_full_price = _price_field()

    class Meta:
        model = Plan
        fields = (
            "code",
            "name",
            "tagline",
            "currency",
            "period",
            "weekly_price",
            "weeks_per_month",
            "monthly_price",
            "monthly_full_price",
            "monthly_discount_percent",
            "yearly_price",
            "yearly_full_price",
            "yearly_discount_percent",
            "auto_renew",
            "limits",
            "features",
            "purchasable",
        )


class StaffPlanSerializer(serializers.ModelSerializer):
    """Everything an admin sets: the weekly price and the two discounts drive
    the whole ladder, so the derived prices are returned read-only alongside."""

    monthly_price = _price_field()
    yearly_price = _price_field()

    class Meta:
        model = Plan
        fields = (
            "id",
            "code",
            "name",
            "tagline",
            "currency",
            "period",
            "weekly_price",
            "weeks_per_month",
            "monthly_discount_percent",
            "yearly_discount_percent",
            "monthly_price",
            "yearly_price",
            "limits",
            "features",
            "is_active",
            "display_order",
        )


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugField()
    billing_period = serializers.ChoiceField(choices=BillingPeriod.choices, default=BillingPeriod.MONTH)
    gateway = serializers.CharField(required=False, allow_blank=True)


class MeterSerializer(serializers.Serializer):
    limit = serializers.IntegerField(allow_null=True, help_text="None means unlimited.")
    used = serializers.IntegerField()
    remaining = serializers.IntegerField(allow_null=True)


class EntitlementsPlanSerializer(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()


class EntitlementsSubscriptionSerializer(serializers.Serializer):
    id = serializers.UUIDField()
    starts_at = serializers.DateTimeField()
    ends_at = serializers.DateTimeField(allow_null=True)
    auto_renew = serializers.BooleanField()
    cancelled = serializers.BooleanField()


class EntitlementsSerializer(serializers.Serializer):
    """What GET /me/subscription/ returns (apps.billing.services.entitlements)."""

    plan = EntitlementsPlanSerializer()
    subscription = EntitlementsSubscriptionSerializer(allow_null=True)
    period = serializers.CharField()
    meters = serializers.DictField(child=MeterSerializer(), help_text=f"Keyed by meter: {', '.join(METERS)}.")
    features = serializers.DictField(
        child=serializers.BooleanField(), help_text=f"Keyed by feature: {', '.join(FEATURES)}."
    )
