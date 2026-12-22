"""Serializers for answer packs: the pack screen, rows grouped by section."""

from urllib.parse import urlsplit

from drf_spectacular.utils import PolymorphicProxySerializer, extend_schema_field
from rest_framework import serializers

from apps.candidates.models import ProfileFact
from apps.taskq.models import TaskRun

from . import documents
from .models import Answer, AnswerPack, ExtensionToken, FormField, GeneratedDocument, PageAnswers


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


class ClaimSerializer(serializers.Serializer):
    sentence = serializers.CharField()
    sources = serializers.ListField(child=serializers.CharField(), help_text='Fact ids, or "job".')


class AnswerSerializer(serializers.ModelSerializer):
    field = FormFieldSerializer(read_only=True)
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    copyable = serializers.SerializerMethodField()
    characters = serializers.SerializerMethodField()
    claims = ClaimSerializer(many=True, read_only=True)
    regenerating = serializers.SerializerMethodField()
    regenerations_left = serializers.SerializerMethodField()

    class Meta:
        model = Answer
        fields: tuple[str, ...] = (
            "id",
            "field",
            "kind",
            "kind_label",
            "value",
            "source",
            "fact_ids",
            "claims",
            "guidance",
            "flagged",
            "edited",
            "draft",
            "previous",
            "copyable",
            "characters",
            "regenerating",
            "regenerations_left",
        )

    def get_copyable(self, obj) -> bool:
        return bool(obj.value) and obj.kind in (Answer.Kind.FILLED, Answer.Kind.WRITTEN)

    def get_characters(self, obj) -> int:
        return len(obj.value)

    def get_regenerating(self, obj) -> bool:
        return obj.task_id is not None

    def get_regenerations_left(self, obj) -> int:
        """0 for answers that aren't written ones."""
        if obj.field.category != FormField.Category.FREE_TEXT:
            return 0
        return max(0, Answer.MAX_REGENERATIONS - obj.regenerations)


class CitedFactSerializer(serializers.ModelSerializer):
    """A fact an answer rests on, for the source panel."""

    class Meta:
        model = ProfileFact
        fields: tuple[str, ...] = ("id", "kind", "data", "status")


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


class PackProgressSerializer(serializers.Serializer):
    stage = serializers.CharField(required=False)
    done = serializers.IntegerField(required=False)
    total = serializers.IntegerField(required=False)


class AnswerPackSerializer(AnswerPackSummarySerializer):
    form = serializers.SerializerMethodField()
    counts = serializers.SerializerMethodField()
    sections = serializers.SerializerMethodField()
    facts = serializers.SerializerMethodField()
    progress = serializers.SerializerMethodField()

    class Meta(AnswerPackSummarySerializer.Meta):
        fields: tuple[str, ...] = (
            *AnswerPackSummarySerializer.Meta.fields,
            "form",
            "counts",
            "sections",
            "facts",
            "progress",
        )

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

    @extend_schema_field(CitedFactSerializer(many=True))
    def get_facts(self, obj) -> list[dict]:
        """The facts the answers rest on, for the source panel: the candidate's own only."""
        ids = {str(fact_id) for answer in self._answers(obj) for fact_id in answer.fact_ids}
        if not ids:
            return []
        facts = ProfileFact.objects.filter(candidate_id=obj.candidate_id, pk__in=ids).order_by(
            "kind", "created_at"
        )
        return list(CitedFactSerializer(facts, many=True).data)

    @extend_schema_field(PackProgressSerializer(allow_null=True))
    def get_progress(self, obj) -> dict | None:
        """While building: the stage, and how many fields are answered of how many."""
        if obj.status in (AnswerPack.Status.READY, AnswerPack.Status.FAILED) or obj.task_id is None:
            return None
        progress = TaskRun.objects.filter(pk=obj.task_id).values_list("progress", flat=True).first()
        return progress or {"stage": obj.status}


class GeneratedDocumentRequestSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=GeneratedDocument.Kind.choices)
    job = serializers.UUIDField(required=False, allow_null=True, default=None)
    programme = serializers.UUIDField(
        required=False,
        allow_null=True,
        default=None,
        help_text="The study programme a statement of purpose is for (required for that kind).",
    )
    country = serializers.CharField(required=False, allow_blank=True, max_length=2, default="")
    include_personal_details = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Date of birth and nationality, only in formats that expect them (Germany, Netherlands, Switzerland).",
    )
    in_local_language = serializers.BooleanField(
        required=False,
        default=False,
        help_text="Write the body in the destination's language (German, Dutch). Ignored for English-language formats.",
    )

    def validate_country(self, value):
        return value.upper()


class CvBulletSerializer(serializers.Serializer):
    """One duty. ``included`` toggles it in the export; a fit-to-page pass or
    the candidate can turn it off, but it always stays here to turn back on."""

    id = serializers.CharField()
    text = serializers.CharField()
    included = serializers.BooleanField()
    flagged = serializers.BooleanField(default=False, help_text="A tightened draft we couldn't fully verify.")
    tightening = serializers.BooleanField(default=False, help_text="Being written again right now.")
    tightenings_left = serializers.IntegerField(default=0)
    has_original = serializers.BooleanField(
        default=False, help_text="Can be restored to what it said before."
    )


class CvRoleSerializer(serializers.Serializer):
    title = serializers.CharField()
    employer = serializers.CharField()
    place = serializers.CharField(allow_blank=True)
    dates = serializers.CharField(allow_blank=True)
    bullets = CvBulletSerializer(many=True)


class CvEducationSerializer(serializers.Serializer):
    qualification = serializers.CharField()
    institution = serializers.CharField()
    dates = serializers.CharField(allow_blank=True)
    detail = serializers.CharField(allow_blank=True, required=False, default="")


class CvContentSerializer(serializers.Serializer):
    """The CV studio's editable content (web.md §9)."""

    kind = serializers.CharField()
    format = serializers.CharField()
    title = serializers.CharField()
    headings = serializers.DictField(
        child=serializers.CharField(), help_text="Section headings, in this format's language."
    )
    tabular = serializers.BooleanField(help_text="The German Lebenslauf's date-column layout.")
    name = serializers.CharField()
    contact = serializers.ListField(child=serializers.CharField())
    town = serializers.CharField(allow_blank=True)
    personal = serializers.ListField(child=serializers.ListField(child=serializers.CharField()))
    summary = serializers.CharField(allow_blank=True)
    experience = CvRoleSerializer(many=True)
    education = CvEducationSerializer(many=True)
    skills = serializers.ListField(child=serializers.CharField())
    certifications = serializers.ListField(child=serializers.CharField())
    languages = serializers.ListField(child=serializers.CharField())
    place_and_date = serializers.CharField(allow_blank=True)
    section_order = serializers.ListField(
        child=serializers.ChoiceField(choices=documents.SECTION_KEYS),
        help_text="The sections in the order the candidate chose, drag-reordered in the editor.",
    )


class CoverLetterContentSerializer(serializers.Serializer):
    kind = serializers.CharField()
    format = serializers.CharField()
    name = serializers.CharField()
    contact = serializers.ListField(child=serializers.CharField())
    date = serializers.CharField()
    recipient = serializers.CharField()
    subject = serializers.CharField()
    salutation = serializers.CharField()
    paragraphs = serializers.ListField(child=serializers.CharField())
    closing = serializers.CharField()


def _cv_bullet(bullet: dict) -> dict:
    return {
        "id": bullet["id"],
        "text": bullet["text"],
        "included": bullet.get("included", True),
        "flagged": bullet.get("flagged", False),
        "tightening": bool(bullet.get("task_id")),
        "tightenings_left": max(0, GeneratedDocument.MAX_TIGHTEN - bullet.get("tightened_count", 0)),
        "has_original": bool(bullet.get("original")),
    }


class GeneratedDocumentSerializer(serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    format_title = serializers.SerializerMethodField()
    job_title = serializers.CharField(source="job.title", default=None, read_only=True)
    programme_name = serializers.CharField(source="programme.name", default=None, read_only=True)
    school_name = serializers.CharField(source="programme.school.name", default=None, read_only=True)
    pdf_url = serializers.SerializerMethodField()
    docx_url = serializers.SerializerMethodField()
    content = serializers.SerializerMethodField()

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
            "programme",
            "programme_name",
            "school_name",
            "include_personal_details",
            "in_local_language",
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

    @extend_schema_field(
        PolymorphicProxySerializer(
            component_name="GeneratedDocumentContent",
            serializers={
                "cv": CvContentSerializer,
                "cover_letter": CoverLetterContentSerializer,
                "statement": CoverLetterContentSerializer,
            },
            resource_type_field_name="kind",
            allow_null=True,
        )
    )
    def get_content(self, obj) -> dict | None:
        content = obj.content
        if not content:
            return None  # still being written (web.md's TaskProgress covers this state)
        if obj.kind != GeneratedDocument.Kind.CV:
            return CoverLetterContentSerializer(content).data
        shaped = {
            **content,
            "experience": [
                {**role, "bullets": [_cv_bullet(bullet) for bullet in role.get("bullets", [])]}
                for role in content.get("experience", [])
            ],
            "section_order": content.get("section_order") or list(documents.SECTION_KEYS),
        }
        return CvContentSerializer(shaped).data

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


class PageQuestionSerializer(serializers.Serializer):
    key = serializers.CharField(max_length=200)
    label = serializers.CharField(max_length=1000)  # type: ignore[assignment]  # an API field named 'label'
    max_length = serializers.IntegerField(required=False, allow_null=True, min_value=1, max_value=10000)


class PageWriteRequestSerializer(serializers.Serializer):
    url = serializers.URLField(max_length=2000)
    title = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    job_text = serializers.CharField(max_length=60000, required=False, allow_blank=True, default="")
    questions = PageQuestionSerializer(many=True, min_length=1, max_length=20)  # type: ignore[call-arg]


class PageAnswersSerializer(serializers.ModelSerializer):
    class Meta:
        model = PageAnswers
        fields: tuple[str, ...] = (
            "id",
            "url",
            "status",
            "answers",
            "error",
            "error_code",
            "created_at",
            "completed_at",
        )


class PageCheckRequestSerializer(serializers.Serializer):
    url = serializers.URLField(max_length=2000)
    text = serializers.CharField(max_length=60000, required=False, allow_blank=True, default="")


class TrackRequestSerializer(serializers.Serializer):
    url = serializers.URLField(max_length=2000)
    title = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    organisation = serializers.CharField(max_length=300, required=False, allow_blank=True, default="")
    applied = serializers.BooleanField(required=False, default=False)


class PackFromUrlSerializer(serializers.Serializer):
    url = serializers.CharField(max_length=1000, help_text="A job's page or its application form.")

    def validate_url(self, value: str) -> str:
        value = value.strip()
        full = value if "://" in value else f"https://{value}"
        parts = urlsplit(full)
        if parts.scheme not in ("http", "https") or "." not in (parts.hostname or ""):
            raise serializers.ValidationError("Paste the whole link, like https://jobs.example.com/123.")
        return full


class LinkNotUsableSerializer(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.ChoiceField(choices=["needs_extension", "not_listed", "unknown_site", "failed_checks"])
    system = serializers.CharField(help_text="The application system, when we know it (Workday, Lever…).")


# --- The CV studio editor (web.md §9) ------------------------------------------


class DocumentFormatSerializer(serializers.Serializer):
    """One destination's CV or résumé format, for the country chips and the
    rules panel ("Germany: photo optional (off)…")."""

    country = serializers.CharField()
    country_name = serializers.CharField()
    code = serializers.CharField()
    title = serializers.CharField()
    pages = serializers.IntegerField()
    paper = serializers.CharField()
    language = serializers.CharField(
        allow_blank=True,
        help_text="The destination's own language when the CV can be written in it; else blank.",
    )
    rules = serializers.ListField(child=serializers.CharField())


class DocumentTextEditSerializer(serializers.Serializer):
    """The CV's profile summary, or a cover letter's body (paragraphs
    separated by a blank line)."""

    value = serializers.CharField(allow_blank=True, max_length=6000, trim_whitespace=False)


class SectionOrderSerializer(serializers.Serializer):
    # Plain strings, checked in services.reorder_sections against SECTION_KEYS: a
    # ChoiceField here would share its enum with CvContentSerializer.section_order,
    # which drf-spectacular can't name unambiguously.
    order = serializers.ListField(
        child=serializers.CharField(),
        min_length=len(documents.SECTION_KEYS),
        max_length=len(documents.SECTION_KEYS),
    )


class BulletOrderSerializer(serializers.Serializer):
    order = serializers.ListField(child=serializers.CharField(), min_length=1, max_length=30)
