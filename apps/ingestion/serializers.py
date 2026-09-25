"""Serializers for the ingestion staff API (apps.ingestion.views)."""

from rest_framework import serializers

from .models import Feed, IngestionRun, RawPosting


class FeedSerializer(serializers.ModelSerializer):
    class Meta:
        model = Feed
        fields = (
            "id",
            "provider",
            "identifier",
            "employer_name",
            "params",
            "country_hint",
            "is_active",
            "poll_interval_hours",
            "status",
            "last_polled_at",
            "consecutive_failures",
            "last_error",
            "open_postings",
        )
        read_only_fields = ("status", "last_polled_at", "consecutive_failures", "last_error", "open_postings")

    def validate(self, attrs):
        provider = attrs.get("provider") or getattr(self.instance, "provider", None)
        params = attrs.get("params") if "params" in attrs else getattr(self.instance, "params", None)
        if provider == Feed.Provider.ADZUNA and not params:
            raise serializers.ValidationError(
                {"params": "A search feed needs at least a country and a query."}
            )
        return attrs


class RawPostingSerializer(serializers.ModelSerializer):
    class Meta:
        model = RawPosting
        fields = (
            "id",
            "feed",
            "external_id",
            "title",
            "company",
            "location_text",
            "countries",
            "remote",
            "employment_type",
            "apply_url",
            "posted_at",
            "salary_min",
            "salary_max",
            "salary_currency",
            "salary_period",
            "salary_is_estimate",
            "first_seen_at",
            "last_seen_at",
            "closed_at",
        )


class IngestionRunSerializer(serializers.ModelSerializer):
    class Meta:
        model = IngestionRun
        fields = (
            "id",
            "feed",
            "status",
            "fetched",
            "created_count",
            "updated_count",
            "closed_count",
            "dropped",
            "error",
            "duration_ms",
            "created_at",
        )
