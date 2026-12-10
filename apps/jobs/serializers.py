"""Serializers for the jobs API: jobs, offer checks, scam reports, and staff moderation."""

from rest_framework import serializers

from apps.rules.models import Route

from . import filters, offers
from .models import (
    Employer,
    Job,
    JobAlertSent,
    JobAlertSettings,
    JobCheck,
    JobSearch,
    OfferCheck,
    ScamReport,
)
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


class PublicOfferCheckCreateSerializer(serializers.Serializer):
    """The public free tool: pasted text only (web.md §3). No file field — an
    upload needs the candidate-bound vault, so it stays a signed-in feature."""

    text = serializers.CharField(max_length=offers.MAX_TEXT, trim_whitespace=True)


class PublicOfferCheckSerializer(serializers.ModelSerializer):
    """What an anonymous caller may read back: the verdict and its evidence from
    their own pasted text, and nothing that belongs to a candidate (no file,
    saved document, or employer link)."""

    verdict_label = serializers.CharField(source="get_verdict_display", read_only=True)
    checks = serializers.JSONField(source="results", read_only=True)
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
            "task_id",
            "created_at",
            "completed_at",
        )

    def get_next_steps(self, obj) -> list[dict]:
        return offers.next_steps(obj) if obj.status == OfferCheck.Status.DONE else []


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
            "saved_document",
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


# --- Search filters, saved searches, apply clicks, similar jobs -----------------


class JobFiltersSerializer(serializers.Serializer):
    """The search filters (apps.jobs.filters.Filters): the list's query
    string, and what a saved search keeps."""

    q = serializers.CharField(
        max_length=120, allow_blank=True, default="", help_text="Words in the job title."
    )
    remote = serializers.BooleanField(default=False)
    cities = serializers.ListField(
        child=serializers.CharField(max_length=80, allow_blank=True),
        max_length=5,
        default=list,
        help_text="Any of these places.",
    )
    route = serializers.CharField(
        max_length=64,
        allow_blank=True,
        default="",
        help_text="A route code: jobs in its country, meeting its salary rule where we check it.",
    )
    meets_salary_threshold = serializers.BooleanField(
        default=False, help_text="Only jobs whose salary passed the visa threshold check."
    )
    language = serializers.ChoiceField(
        choices=filters.LANGUAGES, default="any", help_text="english: leave out jobs that ask for German."
    )
    posted_within = serializers.IntegerField(
        min_value=1, max_value=filters.MAX_POSTED_WITHIN, allow_null=True, default=None, help_text="Days."
    )
    sponsor = serializers.ChoiceField(
        choices=filters.SPONSOR_EVIDENCE,
        default="any",
        help_text="confirmed: the sponsor check passed. register: found on an official sponsor register.",
    )

    def validate_q(self, value: str) -> str:
        return value.strip()

    def validate_cities(self, value: list[str]) -> list[str]:
        return list(dict.fromkeys(city.strip() for city in value if city.strip()))

    def validate_route(self, value: str) -> str:
        if value and not Route.objects.filter(code=value, is_active=True).exists():
            raise serializers.ValidationError("We don't know that route.")
        return value


class JobSearchSerializer(serializers.ModelSerializer):
    """A saved search. With alerts on, the daily digest follows it."""

    filters = JobFiltersSerializer()

    class Meta:
        model = JobSearch
        fields: tuple[str, ...] = ("id", "name", "filters", "alerts", "created_at")
        read_only_fields = ("id", "created_at")

    def validate_name(self, value: str) -> str:
        value = value.strip()
        if not value:
            raise serializers.ValidationError("Give the search a name.")
        return value

    def validate_filters(self, value: dict) -> dict:
        return filters.Filters(**value).as_dict()

    def create(self, validated_data):
        return JobSearch.objects.create(**validated_data)

    def update(self, instance, validated_data):
        for name, value in validated_data.items():
            setattr(instance, name, value)
        instance.save()
        return instance


class ApplyClickSerializer(serializers.Serializer):
    apply_url = serializers.URLField()
    clicked_at = serializers.DateTimeField()


class OfferSaveSerializer(serializers.Serializer):
    keep_anyway = serializers.BooleanField(
        default=False, help_text="Save an offer that didn't pass our checks, as a record."
    )


class GuideSourceSerializer(serializers.Serializer):
    name = serializers.CharField()
    url = serializers.URLField()


class GuideStepSerializer(serializers.Serializer):
    title = serializers.CharField()
    detail = serializers.CharField()
    sources = GuideSourceSerializer(many=True)


class JobOfferGuideSerializer(serializers.Serializer):
    """What a real offer and sponsorship process looks like (apps.jobs.guide)."""

    country = serializers.CharField()
    country_name = serializers.CharField()
    steps_written = serializers.BooleanField(help_text="False: only the rules that hold everywhere, for now.")
    route = serializers.CharField()
    checked_on = serializers.DateField(allow_null=True)
    steps = GuideStepSerializer(many=True)
    red_flags = serializers.ListField(child=serializers.CharField())
    portals = GuideSourceSerializer(many=True, help_text="Official places to find real openings.")
    rules = serializers.ListField(child=serializers.CharField())
