from typing import cast

from rest_framework import serializers

from . import logic as rule_logic
from .models import EligibilityChange, EligibilityResult, NationalityGate, Route, RuleVersion


class RouteSummarySerializer(serializers.ModelSerializer):
    class Meta:
        model = Route
        fields: tuple[str, ...] = (
            "id",
            "code",
            "country",
            "name",
            "family",
            "leads_to_pr",
            "typical_months_to_arrival",
        )


class GapSerializer(serializers.Serializer):
    key = serializers.CharField()
    text = serializers.CharField()
    alternatives = serializers.ListField(child=serializers.CharField(), required=False)
    unknown = serializers.BooleanField(required=False)


class EligibilityResultSerializer(serializers.ModelSerializer):
    route = RouteSummarySerializer()
    gaps = GapSerializer(many=True)

    class Meta:
        model = EligibilityResult
        fields: tuple[str, ...] = ("route", "status", "gaps", "reasons", "uses_stale_rules", "computed_at")


class EligibilityDetailSerializer(EligibilityResultSerializer):
    class Meta(EligibilityResultSerializer.Meta):
        fields: tuple[str, ...] = (
            *EligibilityResultSerializer.Meta.fields,
            "trace",
            "profile_version",
            "ruleset_version",
        )


class EligibilityListSerializer(serializers.Serializer):
    country = serializers.CharField()
    ruleset_version = serializers.IntegerField()
    profile_version = serializers.IntegerField()
    results = EligibilityResultSerializer(many=True)


class CompareRowSerializer(serializers.Serializer):
    country = serializers.CharField()
    name = serializers.CharField()
    best_status = serializers.CharField(allow_null=True)
    best_route = RouteSummarySerializer(allow_null=True)
    counts = serializers.DictField(child=serializers.IntegerField())


class EligibilityChangeSerializer(serializers.ModelSerializer):
    route = RouteSummarySerializer()

    class Meta:
        model = EligibilityChange
        fields: tuple[str, ...] = ("id", "route", "from_status", "to_status", "cause", "created_at")


class RuleProvenanceMixin(serializers.Serializer):
    source_name = serializers.CharField(source="source.name", read_only=True)
    source_url = serializers.URLField(source="source.url", read_only=True)
    is_stale = serializers.BooleanField(read_only=True)


class PublicRuleSerializer(RuleProvenanceMixin, serializers.ModelSerializer):
    class Meta:
        model = RuleVersion
        fields: tuple[str, ...] = (
            "key",
            "group",
            "description",
            "value",
            "unit",
            "closable",
            "effective_from",
            "verified_at",
            "source_name",
            "source_url",
            "is_stale",
        )


class PublicChangeSerializer(RuleProvenanceMixin, serializers.ModelSerializer):
    """One published rule change for the public changelog (web.md §2 /changes)."""

    route = RouteSummarySerializer(read_only=True)

    class Meta:
        model = RuleVersion
        fields: tuple[str, ...] = (
            "route",
            "key",
            "description",
            "value",
            "unit",
            "effective_from",
            "verified_at",
            "source_name",
            "source_url",
            "is_stale",
        )


class PublicGateSerializer(RuleProvenanceMixin, serializers.ModelSerializer):
    class Meta:
        model = NationalityGate
        fields: tuple[str, ...] = (
            "nationality",
            "effect",
            "note",
            "effective_from",
            "verified_at",
            "source_name",
            "source_url",
            "is_stale",
        )


class RouteDetailSerializer(RouteSummarySerializer):
    summary = serializers.CharField()
    requirements = serializers.SerializerMethodField()
    nationality_gates = serializers.SerializerMethodField()
    leads_to = RouteSummarySerializer(many=True)

    class Meta(RouteSummarySerializer.Meta):
        fields: tuple[str, ...] = (
            *RouteSummarySerializer.Meta.fields,
            "summary",
            "requirements",
            "nationality_gates",
            "leads_to",
        )

    def get_requirements(self, obj) -> list[dict]:
        return cast("list[dict]", PublicRuleSerializer(self.context["rules"], many=True).data)

    def get_nationality_gates(self, obj) -> list[dict]:
        return cast("list[dict]", PublicGateSerializer(self.context["gates"], many=True).data)


# --- Staff -----------------------------------------------------------------------


class StaffRouteSerializer(serializers.ModelSerializer):
    class Meta:
        model = Route
        fields: tuple[str, ...] = (
            "id",
            "code",
            "country",
            "name",
            "family",
            "summary",
            "leads_to",
            "leads_to_pr",
            "typical_months_to_arrival",
            "guide_source",
            "is_active",
            "display_order",
        )

    def validate_country(self, value):
        return value.upper()


class RuleVersionSerializer(RuleProvenanceMixin, serializers.ModelSerializer):
    drafted_by_email = serializers.EmailField(source="drafted_by.email", read_only=True, default=None)
    approved_by_email = serializers.EmailField(source="approved_by.email", read_only=True, default=None)

    class Meta:
        model = RuleVersion
        fields: tuple[str, ...] = (
            "id",
            "route",
            "key",
            "group",
            "description",
            "logic",
            "value",
            "unit",
            "gap_text",
            "closable",
            "status",
            "effective_from",
            "effective_to",
            "based_on",
            "source",
            "verified_at",
            "recheck_after",
            "drafted_by_email",
            "submitted_at",
            "approved_by_email",
            "approved_at",
            "review_note",
            "source_name",
            "source_url",
            "is_stale",
        )
        read_only_fields = (
            "status",
            "effective_to",
            "based_on",
            "verified_at",
            "recheck_after",
            "submitted_at",
            "approved_at",
            "review_note",
        )

    def validate_logic(self, value):
        try:
            rule_logic.validate(value)
        except rule_logic.LogicError as exc:
            raise serializers.ValidationError(str(exc)) from exc
        return value

    def validate(self, attrs):
        instance = self.instance
        if instance is not None:
            for locked in ("route", "key"):
                if locked in attrs and attrs[locked] != getattr(instance, locked):
                    raise serializers.ValidationError({locked: "Start a new draft to change this."})
        return attrs


class ApproveSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")
    effective_from = serializers.DateField(required=False)


class RejectSerializer(serializers.Serializer):
    note = serializers.CharField()


class StaffGateSerializer(RuleProvenanceMixin, serializers.ModelSerializer):
    class Meta:
        model = NationalityGate
        fields: tuple[str, ...] = (
            "id",
            "route",
            "nationality",
            "effect",
            "note",
            "effective_from",
            "effective_to",
            "source",
            "verified_at",
            "recheck_after",
            "source_name",
            "source_url",
            "is_stale",
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate_nationality(self, value):
        return value.upper()


class PointsLineSerializer(serializers.Serializer):
    factor = serializers.CharField()
    points = serializers.IntegerField()
    maximum = serializers.IntegerField(allow_null=True)
    basis = serializers.CharField(allow_blank=True)


class WhatIfSerializer(serializers.Serializer):
    change = serializers.CharField()
    overrides = serializers.DictField()
    total = serializers.IntegerField()
    gain = serializers.IntegerField()


class PointsResultSerializer(serializers.Serializer):
    scheme = serializers.CharField()
    total = serializers.IntegerField()
    threshold = serializers.IntegerField(allow_null=True)
    meets_threshold = serializers.BooleanField(allow_null=True)
    lines = PointsLineSerializer(many=True)
    assumptions = serializers.ListField(child=serializers.CharField())
    what_ifs = WhatIfSerializer(many=True)
    source_name = serializers.CharField()
    source_url = serializers.URLField()
    is_stale = serializers.BooleanField()
    inputs = serializers.DictField()
    reference = serializers.DictField(allow_null=True, required=False)


class PointsOverridesSerializer(serializers.Serializer):
    overrides = serializers.DictField(required=False, default=dict)


class PointsToolSerializer(serializers.Serializer):
    inputs = serializers.DictField()


class EligibilityToolSerializer(serializers.Serializer):
    """Typed answers for the free public eligibility tool (web.md §3.3). Every
    answer but the destination is optional: a blank reads as 'we don't know yet',
    never 'no' (apps.rules.context.build)."""

    country = serializers.CharField(max_length=2)
    nationality = serializers.CharField(max_length=2, required=False, default="NG")
    age = serializers.IntegerField(min_value=16, max_value=100, required=False, allow_null=True)
    education = serializers.ChoiceField(
        choices=["secondary", "vocational", "diploma", "bachelor", "master", "doctorate"],
        required=False,
        allow_blank=True,
    )
    work_years = serializers.IntegerField(min_value=0, max_value=50, required=False, default=0)
    english = serializers.ChoiceField(
        choices=["A1", "A2", "B1", "B2", "C1", "C2", "native"], required=False, allow_blank=True
    )
    savings_band = serializers.ChoiceField(
        choices=["under_1m", "1m_5m", "5m_15m", "15m_40m", "over_40m"],
        required=False,
        allow_blank=True,
    )
    dependants = serializers.IntegerField(min_value=0, max_value=20, required=False, default=0)
