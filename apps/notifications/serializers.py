"""Serializers for the notification API (apps.notifications.api)."""

from __future__ import annotations

from rest_framework import serializers

from .models import CHOOSABLE_CHANNELS, Notification


class PreferenceUpdateSerializer(serializers.Serializer):
    category = serializers.ChoiceField(choices=Notification.Category.choices)
    channel = serializers.ChoiceField(choices=[(c, c) for c in CHOOSABLE_CHANNELS])
    enabled = serializers.BooleanField()


class QuietHoursSerializer(serializers.Serializer):
    start = serializers.TimeField(allow_null=True, required=False)
    end = serializers.TimeField(allow_null=True, required=False)


class WhatsAppConnectSerializer(serializers.Serializer):
    """The number to message, as typed. It is normalised (and checked) on save."""

    number = serializers.CharField(max_length=32, required=False, allow_blank=True, trim_whitespace=True)


class WhatsAppConsentSerializer(WhatsAppConnectSerializer):
    """The candidate's settings form: a number and an explicit yes."""

    number = serializers.CharField(max_length=32, trim_whitespace=True)
    consent = serializers.BooleanField()
    code = serializers.CharField(
        max_length=6,
        required=False,
        allow_blank=True,
        default="",
        help_text="The code sent to the number (ask with /api/auth/phone/code/). Not needed for the "
        "account's verified sign-in number.",
    )

    def validate_consent(self, value: bool) -> bool:
        if not value:
            raise serializers.ValidationError("Tick the box to agree to WhatsApp messages.")
        return value


class WhatsAppStateSerializer(serializers.Serializer):
    available = serializers.BooleanField()
    number = serializers.CharField(allow_blank=True)
    number_display = serializers.CharField(allow_blank=True)
    opted_in = serializers.BooleanField()
    opted_in_at = serializers.DateTimeField(allow_null=True)
    account_number = serializers.CharField(allow_blank=True)
    account_number_display = serializers.CharField(allow_blank=True)


class InboxSerializer(serializers.ModelSerializer):
    category_display = serializers.CharField(source="get_category_display", read_only=True)

    class Meta:
        model = Notification
        fields = (
            "id",
            "category",
            "category_display",
            "subject",
            "body",
            "action_url",
            "read_at",
            "created_at",
        )
        read_only_fields = fields


class InboxResponseSerializer(serializers.Serializer):
    """What GET /api/notifications/ returns: the unread count and the latest items."""

    unread = serializers.IntegerField()
    results = InboxSerializer(many=True)
