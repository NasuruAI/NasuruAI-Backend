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


class AddTodoSerializer(serializers.Serializer):
    key = serializers.RegexField(
        r"^[a-z0-9][a-z0-9_.:-]{0,119}$",
        help_text="Stable per thing added, e.g. gb-skilled-worker:english or points:ca_crs:french-clb-7.",
    )
    title = serializers.CharField(max_length=300)
    detail = serializers.CharField(required=False, allow_blank=True, default="", max_length=2000)
    route = serializers.SlugField(required=False, allow_blank=True, default="")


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
