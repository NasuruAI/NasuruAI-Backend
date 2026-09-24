"""Serializers for the jobs API: jobs, offer checks, scam reports, and staff moderation."""

from rest_framework import serializers

from . import offers
from .models import Employer, Job, JobAlertSent, JobAlertSettings, JobCheck, OfferCheck, ScamReport
from .normalize import domain_of


class JobCheckSerializer(serializers.ModelSerializer):
    check = serializers.CharField(source="kind", read_only=True)
    label = serializers.CharField(source="get_kind_display", read_only=True)  # type: ignore[assignment]  # an API field named 'label'

    class Meta:
        model = JobCheck
        fields: tuple[str, ...] = (
            "check",
            "label",
            "outcome",
            "points",
            "max_points",
            "evidence",
            "source_url",
            "checked_at",
        )


class JobSerializer(serializers.ModelSerializer):
    employer = serializers.CharField(source="employer.name", read_only=True)

    class Meta:
        model = Job
        fields: tuple[str, ...] = (
            "id",
            "title",
            "employer",
            "country",
            "location_text",
            "remote",
            "employment_type",
            "apply_url",
            "salary_min",
            "salary_max",
            "salary_currency",
            "salary_period",
            "salary_is_estimate",
            "posted_at",
            "trust_score",
            "trust_band",
            "checked_at",
        )


class JobDetailSerializer(JobSerializer):
    checks = JobCheckSerializer(many=True, read_only=True)

    class Meta(JobSerializer.Meta):
        fields: tuple[str, ...] = (*JobSerializer.Meta.fields, "description_html", "checks")


class EmployerSerializer(serializers.ModelSerializer):
    open_jobs = serializers.IntegerField(read_only=True, default=None)

    class Meta:
        model = Employer
        fields: tuple[str, ...] = (
            "id",
            "name",
            "normalized_name",
            "country",
            "domain",
            "registry_status",
            "registry_name",
            "registry_number",
            "registry_checked_at",
            "is_blocked",
            "moderation_note",
            "open_jobs",
        )
        read_only_fields = (
            "name",
            "normalized_name",
            "country",
            "registry_status",
            "registry_name",
            "registry_number",
            "registry_checked_at",
        )

    def validate_domain(self, value):
        return domain_of(value)


class StaffJobSerializer(JobDetailSerializer):
    class Meta(JobDetailSerializer.Meta):
        fields: tuple[str, ...] = (
            *JobDetailSerializer.Meta.fields,
            "visible",
            "hidden_by_moderator",
            "moderation_note",
            "closed_at",
        )


class ModerationNoteSerializer(serializers.Serializer):
    note = serializers.CharField(required=False, allow_blank=True, default="")


# --- Offer checks and scam reports (M2-9, M2-10) --------------------------------


class OfferCheckCreateSerializer(serializers.Serializer):
    text = serializers.CharField(
        required=False, allow_blank=True, max_length=offers.MAX_TEXT, trim_whitespace=True
    )
    file = serializers.FileField(required=False)

    def validate(self, attrs):
        if not attrs.get("text") and not attrs.get("file"):
            raise serializers.ValidationError("Paste the offer, or upload it as a PDF or a screenshot.")
        return attrs


class OfferCheckSerializer(serializers.ModelSerializer):
    verdict_label = serializers.CharField(source="get_verdict_display", read_only=True)
    checks = serializers.JSONField(source="results", read_only=True)
    has_file = serializers.SerializerMethodField()
    next_steps = serializers.SerializerMethodField()

    class Meta:
        model = OfferCheck
        fields: tuple[str, ...] = (
            "id",
            "status",
            "verdict",
            "verdict_label",
            "checks",
            "extracted",
            "next_steps",
            "error",
            "has_file",
            "task_id",
            "employer",
            "created_at",
            "completed_at",
        )

    def get_has_file(self, obj) -> bool:
        return bool(obj.file)

    def get_next_steps(self, obj) -> list[dict]:
        return offers.next_steps(obj) if obj.status == OfferCheck.Status.DONE else []


class ReportSerializer(serializers.Serializer):
    details = serializers.CharField(required=False, allow_blank=True, max_length=5000, default="")
    anonymous = serializers.BooleanField(required=False, default=True)
    consent_to_publish = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Let us add it to the public scam list once staff confirm it.",
    )


class MyReportSerializer(serializers.ModelSerializer):
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = ScamReport
        fields: tuple[str, ...] = (
            "id",
            "status",
            "status_label",
            "job",
            "offer_check",
            "company_name",
            "anonymous",
            "consent_to_publish",
            "created_at",
        )


class StaffScamReportSerializer(serializers.ModelSerializer):
    reporter = serializers.SerializerMethodField()
    job_title = serializers.CharField(source="job.title", default=None, read_only=True)
    offer_verdict = serializers.CharField(source="offer_check.verdict", default=None, read_only=True)
    offer_checks = serializers.JSONField(source="offer_check.results", default=None, read_only=True)
    reports_on_job = serializers.SerializerMethodField()

    class Meta:
        model = ScamReport
        fields: tuple[str, ...] = (
            "id",
            "status",
            "reporter",
            "anonymous",
            "consent_to_publish",
            "job",
            "job_title",
            "employer",
            "offer_check",
            "offer_verdict",
            "offer_checks",
            "company_name",
            "sender_domain",
            "details",
            "reports_on_job",
            "reviewed_by",
            "reviewed_at",
            "review_note",
            "public_summary",
            "published",
            "created_at",
        )

    def get_reporter(self, obj) -> str | None:
        """Staff see who reported only when the reporter chose to be named."""
        return None if obj.anonymous or obj.reporter_id is None else obj.reporter.email

    def get_reports_on_job(self, obj) -> int:
        return obj.job.reports.count() if obj.job_id else 0


class ReviewSerializer(serializers.Serializer):
    confirm = serializers.BooleanField()
    note = serializers.CharField(required=False, allow_blank=True, default="")
    public_summary = serializers.CharField(required=False, allow_blank=True, max_length=300, default="")
    publish = serializers.BooleanField(required=False, default=False)


class PublicScamSerializer(serializers.Serializer):
    company_name = serializers.CharField()
    sender_domain = serializers.CharField()
    summary = serializers.CharField()
    confirmed_at = serializers.DateTimeField()


class JobAlertSettingsSerializer(serializers.ModelSerializer):
    """US-204. Channels are the `job_alert` notification preferences."""

    min_fit = serializers.IntegerField(min_value=0, max_value=100, required=False)
    max_jobs = serializers.IntegerField(min_value=1, max_value=20, required=False)

    class Meta:
        model = JobAlertSettings
        fields: tuple[str, ...] = ("enabled", "min_fit", "max_jobs", "last_digest_on")
        read_only_fields = ("last_digest_on",)


class JobAlertSentSerializer(serializers.ModelSerializer):
    title = serializers.CharField(source="job.title", read_only=True)
    employer = serializers.CharField(source="job.employer.name", read_only=True)

    class Meta:
        model = JobAlertSent
        fields: tuple[str, ...] = ("job", "title", "employer", "digest_on", "fit_score")
