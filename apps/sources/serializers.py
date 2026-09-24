from rest_framework import serializers

from .models import Fact, FreshnessLog, FxRate, ReviewItem, Source


class ProvenanceField(serializers.Serializer):
    """The SourceLine every client renders (ui/design-system.md §8.2)."""

    source_id = serializers.UUIDField(source="source.id")
    source_name = serializers.CharField(source="source.name")
    source_url = serializers.URLField(source="source.url")
    publisher = serializers.CharField(source="source.publisher")
    verified_at = serializers.DateTimeField()
    recheck_after = serializers.DateTimeField()
    is_stale = serializers.BooleanField()


class PublicSourceSerializer(serializers.ModelSerializer):
    is_stale = serializers.BooleanField(read_only=True)

    class Meta:
        model = Source
        fields: tuple[str, ...] = (
            "id",
            "name",
            "url",
            "publisher",
            "country",
            "kind",
            "licence",
            "last_verified_at",
            "is_stale",
        )


class PublicFactSerializer(serializers.ModelSerializer):
    provenance = serializers.SerializerMethodField()

    class Meta:
        model = Fact
        fields: tuple[str, ...] = ("key", "label", "country", "value", "unit", "provenance")

    def get_provenance(self, obj) -> dict:
        return ProvenanceField(obj).data


class ConversionSerializer(serializers.Serializer):
    amount = serializers.DecimalField(max_digits=18, decimal_places=2, min_value=0)
    currency = serializers.RegexField(r"^[A-Za-z]{3}$")
    quote = serializers.RegexField(r"^[A-Za-z]{3}$", required=False, default="NGN")
    kind = serializers.ChoiceField(choices=FxRate.Kind.choices, required=False)


class ConversionResultSerializer(serializers.Serializer):
    amount = serializers.CharField()
    currency = serializers.CharField()
    converted = serializers.CharField()
    quote = serializers.CharField()
    rate = serializers.CharField()
    kind = serializers.CharField()
    as_of = serializers.DateField()
    source_name = serializers.CharField()
    source_url = serializers.URLField()
    is_stale = serializers.BooleanField()


class FreshnessRowSerializer(serializers.Serializer):
    country = serializers.CharField()
    facts = serializers.IntegerField()
    fresh = serializers.IntegerField()
    stale = serializers.IntegerField()
    fresh_percent = serializers.FloatField(allow_null=True)
    sources = serializers.IntegerField()
    sources_failing = serializers.IntegerField()
    reviews_open = serializers.IntegerField()
    reviews_overdue = serializers.IntegerField()


# --- Staff -------------------------------------------------------------------


class SourceSerializer(serializers.ModelSerializer):
    is_stale = serializers.BooleanField(read_only=True)
    open_reviews = serializers.IntegerField(read_only=True, required=False)

    class Meta:
        model = Source
        fields: tuple[str, ...] = (
            "id",
            "name",
            "url",
            "publisher",
            "country",
            "kind",
            "licence",
            "is_active",
            "watch",
            "watch_interval_hours",
            "freshness_days",
            "status",
            "last_fetched_at",
            "last_changed_at",
            "last_verified_at",
            "consecutive_failures",
            "last_error",
            "notes",
            "is_stale",
            "open_reviews",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "status",
            "last_fetched_at",
            "last_changed_at",
            "last_verified_at",
            "consecutive_failures",
            "last_error",
            "created_at",
            "updated_at",
        )

    def validate_country(self, value: str) -> str:
        value = value.upper()
        if value and len(value) != 2:
            raise serializers.ValidationError("Use a two-letter ISO country code, or leave blank.")
        return value


class ReviewItemSerializer(serializers.ModelSerializer):
    source = PublicSourceSerializer(read_only=True)  # type: ignore[assignment]  # an API field named 'source'
    is_overdue = serializers.BooleanField(read_only=True)
    resolved_by_email = serializers.EmailField(source="resolved_by.email", read_only=True, default=None)

    class Meta:
        model = ReviewItem
        fields: tuple[str, ...] = (
            "id",
            "source",
            "kind",
            "status",
            "detail",
            "diff",
            "detected_at",
            "due_at",
            "is_overdue",
            "resolved_by_email",
            "resolved_at",
            "resolution_note",
        )


class ResolveSerializer(serializers.Serializer):
    resolution = serializers.ChoiceField(
        choices=[
            ReviewItem.Status.NO_CHANGE_NEEDED,
            ReviewItem.Status.CHANGE_DRAFTED,
            ReviewItem.Status.DISMISSED,
        ]
    )
    note = serializers.CharField(max_length=2000, trim_whitespace=True)


class VerifySerializer(serializers.Serializer):
    note = serializers.CharField(max_length=2000, trim_whitespace=True)


class FreshnessLogSerializer(serializers.ModelSerializer):
    actor_email = serializers.EmailField(source="actor.email", read_only=True, default=None)

    class Meta:
        model = FreshnessLog
        fields: tuple[str, ...] = ("id", "action", "actor_email", "facts_reverified", "note", "created_at")


class FxRateSerializer(serializers.ModelSerializer):
    provenance = serializers.SerializerMethodField()

    class Meta:
        model = FxRate
        fields: tuple[str, ...] = (
            "id",
            "base",
            "quote",
            "kind",
            "rate",
            "as_of",
            "source",
            "verified_at",
            "provenance",
        )
        read_only_fields = ("verified_at",)

    def get_provenance(self, obj) -> dict:
        return ProvenanceField(obj).data

    def validate(self, attrs):
        for field in ("base", "quote"):
            if field in attrs:
                attrs[field] = attrs[field].upper()
        return attrs


class FactSerializer(serializers.ModelSerializer):
    provenance = serializers.SerializerMethodField()

    class Meta:
        model = Fact
        fields: tuple[str, ...] = (
            "id",
            "key",
            "label",
            "country",
            "value",
            "unit",
            "notes",
            "source",
            "verified_at",
            "provenance",
        )
        read_only_fields = ("verified_at",)

    def get_provenance(self, obj) -> dict:
        return ProvenanceField(obj).data
