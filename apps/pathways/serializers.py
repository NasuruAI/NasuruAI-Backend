"""Serializers for the plan API (apps.pathways.views)."""

from rest_framework import serializers

from .models import RouteCost, Todo


class TodoSerializer(serializers.ModelSerializer):
    route_code = serializers.CharField(source="route.code", default=None, read_only=True)

    class Meta:
        model = Todo
        fields = ("id", "key", "title", "detail", "route_code", "status", "sort_order", "done_at", "version")


class ChoosePlanSerializer(serializers.Serializer):
    codes = serializers.ListField(child=serializers.SlugField(), min_length=1, max_length=2)


class TodoUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    done = serializers.BooleanField()


class RouteCostSerializer(serializers.ModelSerializer):
    class Meta:
        model = RouteCost
        fields = (
            "id",
            "route",
            "category",
            "label",
            "amount",
            "currency",
            "per",
            "quantity",
            "optional",
            "source",
            "verified_at",
            "recheck_after",
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate_currency(self, value):
        return value.upper()
