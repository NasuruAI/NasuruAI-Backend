"""Serializers for answer packs: the pack screen, rows grouped by section."""

from rest_framework import serializers

from . import documents
from .models import Answer, AnswerPack, ExtensionToken, FormField, GeneratedDocument


class FormFieldSerializer(serializers.ModelSerializer):
    type = serializers.CharField(source="field_type")

    class Meta:
        model = FormField
        fields: tuple[str, ...] = (
            "key",
            "label",
            "help_text",
            "type",
            "options",
            "required",
            "max_length",
            "category",
            "section",
        )


class AnswerSerializer(serializers.ModelSerializer):
    field = FormFieldSerializer(read_only=True)
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    copyable = serializers.SerializerMethodField()
    characters = serializers.SerializerMethodField()

    class Meta:
        model = Answer
        fields: tuple[str, ...] = (
            "id",
            "field",
            "kind",
            "kind_label",
            "value",
            "source",
            "guidance",
            "flagged",
            "edited",
            "copyable",
            "characters",
        )

    def get_copyable(self, obj) -> bool:
        return bool(obj.value) and obj.kind in (Answer.Kind.FILLED, Answer.Kind.WRITTEN)

    def get_characters(self, obj) -> int:
        return len(obj.value)


class AnswerPackSummarySerializer(serializers.ModelSerializer):
    job_title = serializers.CharField(source="job.title", read_only=True)
    employer = serializers.CharField(source="job.employer.name", read_only=True)
    status_label = serializers.CharField(source="get_status_display", read_only=True)

    class Meta:
        model = AnswerPack
        fields: tuple[str, ...] = (
            "id",
            "job",
            "job_title",
            "employer",
            "status",
            "status_label",
            "profile_version",
            "task_id",
            "error",
            "error_code",
            "created_at",
            "completed_at",
        )


class AnswerPackSerializer(AnswerPackSummarySerializer):
    form = serializers.SerializerMethodField()
    counts = serializers.SerializerMethodField()
    sections = serializers.SerializerMethodField()

    class Meta(AnswerPackSummarySerializer.Meta):
        fields: tuple[str, ...] = (*AnswerPackSummarySerializer.Meta.fields, "form", "counts", "sections")

    def _answers(self, obj):
        if not hasattr(obj, "_ordered_answers"):
            obj._ordered_answers = list(obj.answers.select_related("field").order_by("field__order"))
        return obj._ordered_answers

    def get_form(self, obj) -> dict | None:
        schema = obj.form_schema
        if schema is None:
            return None
        return {"ats": schema.ats, "apply_url": schema.source_url or obj.job.apply_url, "note": schema.note}

    def get_counts(self, obj) -> dict:
        counts = dict.fromkeys(Answer.Kind.values, 0)
        for answer in self._answers(obj):
            counts[answer.kind] += 1
        return counts

    def get_sections(self, obj) -> list[dict]:
        sections: dict[str, list] = {}
        for answer in self._answers(obj):
            sections.setdefault(answer.field.section or "Application", []).append(
                AnswerSerializer(answer).data
            )
        return [{"section": name, "answers": rows} for name, rows in sections.items()]


class GeneratedDocumentRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=GeneratedDocument.Kind.choices)
    job = serializers.UUIDField(required=False, allow_null=True, default=None)
    country = serializers.CharField(required=False, allow_blank=True, max_length=2, default="")
    include_personal_details = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Date of birth and nationality, only in formats that expect them (Germany, Netherlands, Switzerland).",
    )

    def validate_country(self, value):
        return value.upper()


class GeneratedDocumentSerializer(serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    format_title = serializers.SerializerMethodField()
    job_title = serializers.CharField(source="job.title", default=None, read_only=True)
    pdf_url = serializers.SerializerMethodField()
    docx_url = serializers.SerializerMethodField()

    class Meta:
        model = GeneratedDocument
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "kind_label",
            "country",
            "format_title",
            "job",
            "job_title",
            "include_personal_details",
            "profile_version",
            "status",
            "pages",
            "over_length",
            "flagged",
            "guidance",
            "content",
            "pdf_url",
            "docx_url",
            "task_id",
            "error",
            "error_code",
            "created_at",
        )

    def get_format_title(self, obj) -> str:
        return documents.format_for(obj.country).title

    # Files are encrypted in storage (the vault), so they're served decrypted
    # through the API to their owner, never by a storage URL.
    def get_pdf_url(self, obj) -> str | None:
        return f"/api/ai/v1/me/generated-documents/{obj.pk}/download/?format=pdf" if obj.pdf else None

    def get_docx_url(self, obj) -> str | None:
        return f"/api/ai/v1/me/generated-documents/{obj.pk}/download/?format=docx" if obj.docx else None


class AnswerEditSerializer(serializers.Serializer):
    value = serializers.CharField(allow_blank=True, max_length=10000, trim_whitespace=False)


# --- The browser extension (M3-9) -------------------------------------------------


class ExtensionTokenSerializer(serializers.ModelSerializer):
    active = serializers.BooleanField(source="is_active", read_only=True)

    class Meta:
        model = ExtensionToken
        fields: tuple[str, ...] = (
            "id",
            "prefix",
            "device_label",
            "scopes",
            "created_at",
            "last_used_at",
            "expires_at",
            "active",
        )


class PairRequestSerializer(serializers.Serializer):
    code = serializers.RegexField(r"^\d{6}$")
    device_label = serializers.CharField(required=False, allow_blank=True, max_length=80, default="")


class PageFieldSerializer(serializers.Serializer):
    key = serializers.CharField(max_length=200)
    label = serializers.CharField(max_length=1000, allow_blank=True)  # type: ignore[assignment]  # an API field named 'label'
    type = serializers.CharField(max_length=20, default="text")
    options = serializers.ListField(
        child=serializers.DictField(), required=False, default=list, max_length=500
    )
    required = serializers.BooleanField(required=False, default=False)  # type: ignore[assignment]  # an API field named 'required'
    max_length = serializers.IntegerField(required=False, allow_null=True, min_value=1)
    autocomplete = serializers.CharField(required=False, allow_blank=True, max_length=80, default="")


class MatchRequestSerializer(serializers.Serializer):
    url = serializers.URLField(max_length=2000)
    # An API field named 'fields'; max_length goes to the ListSerializer many=True builds.
    fields = PageFieldSerializer(many=True, max_length=200)  # type: ignore[assignment, call-arg]
