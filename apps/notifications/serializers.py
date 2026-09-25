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
