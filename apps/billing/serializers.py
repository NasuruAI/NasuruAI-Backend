"""Serializers for the billing API (apps.billing.views)."""

from __future__ import annotations

from rest_framework import serializers

from .models import FEATURES, METERS, Plan


class PlanSerializer(serializers.ModelSerializer):
    purchasable = serializers.BooleanField(source="is_purchasable", read_only=True)

    class Meta:
        model = Plan
        fields = (
            "code",
            "name",
            "tagline",
            "price_amount",
            "currency",
            "period",
            "duration_days",
            "auto_renew",
            "limits",
            "features",
            "purchasable",
        )


class StaffPlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = Plan
        fields = (
            "id",
            "code",
            "name",
            "tagline",
            "price_amount",
            "currency",
            "period",
            "duration_days",
            "auto_renew",
            "limits",
            "features",
            "is_active",
            "display_order",
        )


class CheckoutSerializer(serializers.Serializer):
    plan = serializers.SlugField()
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
