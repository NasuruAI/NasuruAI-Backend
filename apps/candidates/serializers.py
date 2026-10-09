from datetime import date

from django.utils import timezone
from rest_framework import serializers

from .models import (
    DESTINATIONS,
    Candidate,
    CandidateDocument,
    CandidateOccupation,
    DestinationChoice,
    DocumentAccess,
    FundsCheck,
    OccupationCode,
    ProfileFact,
    Questionnaire,
    UploadSession,
)


class CandidateDocumentSerializer(serializers.ModelSerializer):
    class Meta:
        model = CandidateDocument
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "original_filename",
            "content_type",
            "size_bytes",
            "status",
            "extraction_task_id",
            "extraction_error",
            "facts_extracted",
            "label",
            "issued_on",
            "expires_on",
            "created_at",
        )


class CandidateDocumentUploadSerializer(serializers.Serializer):
    file = serializers.FileField()
    kind = serializers.ChoiceField(choices=CandidateDocument.Kind.choices)


class DocumentDetailsSerializer(serializers.Serializer):
    label = serializers.CharField(required=False, allow_blank=True, max_length=120)  # type: ignore[assignment]  # an API field named 'label'
    issued_on = serializers.DateField(required=False, allow_null=True)
    expires_on = serializers.DateField(required=False, allow_null=True)


class DocumentAccessSerializer(serializers.ModelSerializer):
    class Meta:
        model = DocumentAccess
        fields: tuple[str, ...] = ("document_id", "document_kind", "action", "actor_label", "created_at")


class UploadSessionCreateSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CandidateDocument.Kind.choices)
    filename = serializers.CharField(max_length=255)
    size_bytes = serializers.IntegerField(min_value=1)
    sha256 = serializers.CharField(min_length=64, max_length=64)


class UploadSessionSerializer(serializers.ModelSerializer):
    total_chunks = serializers.IntegerField(read_only=True)
    received = serializers.SerializerMethodField()

    class Meta:
        model = UploadSession
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "filename",
            "size_bytes",
            "chunk_size",
            "total_chunks",
            "received",
            "status",
            "expires_at",
            "document",
        )

    def get_received(self, obj) -> list[int]:
        return sorted(obj.parts.values_list("index", flat=True))


class FundsCheckRequestSerializer(serializers.Serializer):
    documents = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=6)
    route = serializers.SlugField(required=False, allow_blank=True, default="", help_text="e.g. gb-student")


class FundsCheckSerializer(serializers.ModelSerializer):
    documents: serializers.PrimaryKeyRelatedField = serializers.PrimaryKeyRelatedField(
        many=True, read_only=True
    )
    route = serializers.CharField(source="route.code", default=None, read_only=True)

    class Meta:
        model = FundsCheck
        fields: tuple[str, ...] = (
            "id",
            "documents",
            "route",
            "status",
            "extracted",
            "results",
            "task_id",
            "error",
            "created_at",
        )


class ProfileFactSerializer(serializers.ModelSerializer):
    source_document = serializers.SerializerMethodField()

    class Meta:
        model = ProfileFact
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "data",
            "status",
            "origin",
            "source_document",
            "source_page",
            "source_excerpt",
            "version",
            "viewed_at",
            "confirmed_at",
            "created_at",
            "updated_at",
        )

    def get_source_document(self, obj) -> dict | None:
        if obj.source_document_id is None:
            return None
        return {"id": str(obj.source_document_id), "original_filename": obj.source_document.original_filename}


class NewFactSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=ProfileFact.Kind.choices)
    data = serializers.JSONField()  # type: ignore[assignment]  # an API field named 'data'


class FactEditSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    data = serializers.JSONField()  # type: ignore[assignment]  # an API field named 'data'


class FactVersionSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)


class FactIdsSerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), max_length=500)


def _country_code(value: str) -> str:
    value = (value or "").upper()
    if value and (len(value) != 2 or not value.isalpha()):
        raise serializers.ValidationError("Use a two-letter country code.")
    return value


class RefusalSerializer(serializers.Serializer):
    country = serializers.CharField(max_length=2)
    year = serializers.IntegerField(min_value=1980, max_value=2100)
    visa_type = serializers.CharField(max_length=80, allow_blank=True, required=False, default="")

    def validate_country(self, value):
        return _country_code(value)


class QuestionnaireSerializer(serializers.ModelSerializer):
    refusals = RefusalSerializer(many=True, required=False)

    class Meta:
        model = Questionnaire
        fields: tuple[str, ...] = (
            "nationality",
            "second_nationality",
            "date_of_birth",
            "marital_status",
            "dependants",
            "partner_accompanying",
            "savings_band",
            "previous_refusals",
            "refusals",
            "history_gaps",
            "open_to_study",
            "open_to_retrain",
            "completed_at",
        )
        read_only_fields = ("completed_at",)
        extra_kwargs = {"dependants": {"max_value": 15}}

    def validate_nationality(self, value):
        return _country_code(value)

    def validate_second_nationality(self, value):
        return _country_code(value)

    def validate_date_of_birth(self, value: date | None):
        if value is None:
            return value
        today = timezone.localdate()  # the configured zone, not the server's
        age = today.year - value.year - ((today.month, today.day) < (value.month, value.day))
        if not 15 <= age <= 80:
            raise serializers.ValidationError("Check the date of birth: that makes you under 15 or over 80.")
        return value

    def validate(self, attrs):
        if attrs.get("previous_refusals") is False and attrs.get("refusals"):
            raise serializers.ValidationError({"refusals": "You said you have no previous refusals."})
        return attrs


class DestinationChoiceSerializer(serializers.ModelSerializer):
    name = serializers.SerializerMethodField()

    class Meta:
        model = DestinationChoice
        fields: tuple[str, ...] = ("id", "country", "name", "active", "chosen_at", "archived_at")

    def get_name(self, obj) -> str:
        return DESTINATIONS[obj.country]


class DestinationStatusSerializer(serializers.Serializer):
    active = DestinationChoiceSerializer(allow_null=True)
    history = DestinationChoiceSerializer(many=True)
    in_first_choice_grace = serializers.BooleanField()
    next_switch_allowed_at = serializers.DateTimeField(allow_null=True)


class ChooseDestinationSerializer(serializers.Serializer):
    country = serializers.CharField(max_length=2)


class OccupationCodeSerializer(serializers.ModelSerializer):
    class Meta:
        model = OccupationCode
        fields: tuple[str, ...] = ("system", "code", "title", "teer")


class OccupationSuggestionSerializer(serializers.Serializer):
    system = serializers.CharField()
    code = serializers.CharField()
    title = serializers.CharField()
    matched_title = serializers.CharField()


class CandidateOccupationSerializer(serializers.ModelSerializer):
    class Meta:
        model = CandidateOccupation
        fields: tuple[str, ...] = ("system", "code", "title", "mapped", "created_at")


class ChooseOccupationSerializer(serializers.Serializer):
    system = serializers.ChoiceField(choices=OccupationCode.System.choices)
    code = serializers.CharField(max_length=20)


class MeSerializer(serializers.ModelSerializer):
    email = serializers.EmailField(source="user.email")
    first_name = serializers.CharField(source="user.first_name")
    destination = serializers.SerializerMethodField()
    counts = serializers.SerializerMethodField()
    questionnaire_complete = serializers.SerializerMethodField()

    class Meta:
        model = Candidate
        fields: tuple[str, ...] = (
            "id",
            "email",
            "first_name",
            "origin_country",
            "profile_version",
            "destination",
            "counts",
            "questionnaire_complete",
            "onboarding_completed_at",
        )

    def get_destination(self, obj) -> str | None:
        active = obj.destinations.filter(active=True).first()
        return active.country if active else None

    def get_counts(self, obj) -> dict:
        facts = obj.facts
        return {
            "documents": obj.documents.count(),
            "facts_unconfirmed": facts.filter(status=ProfileFact.Status.UNCONFIRMED).count(),
            "facts_confirmed": facts.filter(status=ProfileFact.Status.CONFIRMED).count(),
        }

    def get_questionnaire_complete(self, obj) -> bool:
        questionnaire = getattr(obj, "questionnaire", None)
        return bool(questionnaire and questionnaire.completed_at)


class ErasureSerializer(serializers.Serializer):
    password = serializers.CharField(write_only=True)
    confirm = serializers.CharField(help_text='Type "DELETE MY DATA".')

    def validate_confirm(self, value):
        if value.strip() != "DELETE MY DATA":
            raise serializers.ValidationError('Type "DELETE MY DATA" to confirm.')
        return value
