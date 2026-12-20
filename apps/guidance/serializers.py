"""Serializers for guidance (prefixed to keep OpenAPI component names unique)."""

from rest_framework import serializers

from .models import (
    ArrivalItem,
    ChecklistItem,
    CredentialGuide,
    CredentialRequest,
    GuideAnswer,
    HelpConversation,
    HelpMessage,
    PortalFee,
)

_SOURCED = ("source", "verified_at", "recheck_after")


class GuideQuestionSerializer(serializers.Serializer):
    route = serializers.SlugField()
    question = serializers.CharField(min_length=8, max_length=500)


class GuideAnswerSerializer(serializers.ModelSerializer):
    route = serializers.CharField(source="route.code", read_only=True)

    class Meta:
        model = GuideAnswer
        fields: tuple[str, ...] = (
            "id",
            "route",
            "question",
            "status",
            "answer",
            "citations",
            "partial",
            "task_id",
            "created_at",
        )


class GuideChecklistItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = ChecklistItem
        fields: tuple[str, ...] = (
            "id",
            "route",
            "key",
            "title",
            "detail",
            "document_kind",
            "rule_key",
            "order",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")


class GuidePortalFeeSerializer(serializers.ModelSerializer):
    class Meta:
        model = PortalFee
        fields: tuple[str, ...] = (
            "id",
            "portal",
            "country",
            "label",
            "amount",
            "currency",
            "url",
            "card_notes",
            "alternatives",
            "order",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")


class GuideCredentialGuideSerializer(serializers.ModelSerializer):
    class Meta:
        model = CredentialGuide
        fields: tuple[str, ...] = (
            "id",
            "institution",
            "steps",
            "typical_days",
            "fee_text",
            "delivery_options",
            "letter_template",
            "notes",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate(self, attrs):
        from apps.jobs.normalize import normalize_name

        attrs["normalized_institution"] = normalize_name(
            attrs.get("institution") or getattr(self.instance, "institution", "")
        )
        return attrs


class GuideCredentialRequestSerializer(serializers.ModelSerializer):
    class Meta:
        model = CredentialRequest
        fields: tuple[str, ...] = (
            "id",
            "guide",
            "institution",
            "recipient",
            "status",
            "requested_on",
            "notes",
            "version",
            "created_at",
        )
        read_only_fields = ("version", "created_at")


class GuideCredentialUpdateSerializer(serializers.Serializer):
    version = serializers.IntegerField(min_value=1)
    status = serializers.ChoiceField(choices=CredentialRequest.Status.choices, required=False)
    requested_on = serializers.DateField(required=False, allow_null=True)
    notes = serializers.CharField(required=False, allow_blank=True, max_length=5000)


class GuideArrivalItemSerializer(serializers.ModelSerializer):
    class Meta:
        model = ArrivalItem
        fields: tuple[str, ...] = (
            "id",
            "country",
            "city",
            "category",
            "title",
            "detail",
            "due_within_days",
            "is_scam_warning",
            "order",
            *_SOURCED,
        )
        read_only_fields = ("verified_at", "recheck_after")


class GuideArrivalDoneSerializer(serializers.Serializer):
    done = serializers.BooleanField()


class HelpMessageInputSerializer(serializers.Serializer):
    message = serializers.CharField(max_length=1000)
    conversation = serializers.UUIDField(required=False, allow_null=True)
    route = serializers.SlugField(required=False, allow_blank=True, default="")


class HelpCitationSerializer(serializers.Serializer):
    source_id = serializers.CharField()
    name = serializers.CharField()
    url = serializers.CharField()
    quote = serializers.CharField()
    page_changed = serializers.BooleanField(required=False)


class HelpMessageSerializer(serializers.ModelSerializer):
    citations = HelpCitationSerializer(many=True, read_only=True)
    offer_support = serializers.SerializerMethodField(
        help_text="Show the WhatsApp button with this message: a person was asked for, or we couldn't answer."
    )

    class Meta:
        model = HelpMessage
        fields: tuple[str, ...] = (
            "id",
            "role",
            "kind",
            "text",
            "citations",
            "partial",
            "offer_support",
            "task_id",
            "created_at",
        )

    def get_offer_support(self, message) -> bool:
        return message.kind in ("human", "not_found", "off_topic", "failed")


class HelpConversationSerializer(serializers.ModelSerializer):
    messages = HelpMessageSerializer(many=True, read_only=True)
    answering = serializers.SerializerMethodField()

    class Meta:
        model = HelpConversation
        fields: tuple[str, ...] = ("id", "messages", "answering", "created_at")

    def get_answering(self, conversation) -> bool:
        return any(message.kind == "answering" for message in conversation.messages.all())
