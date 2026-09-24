"""Serializers for notification settings and devices."""

from rest_framework import serializers

from .models import Category, Channel, Device


class DeviceSerializer(serializers.ModelSerializer):
    class Meta:
        model = Device
        fields: tuple[str, ...] = ("id", "token", "platform", "app_version", "enabled", "last_seen_at")
        read_only_fields = ("enabled", "last_seen_at")
        extra_kwargs: dict[str, dict] = {
            "token": {"validators": []}
        }  # re-registering a token moves it, it isn't an error


class PreferenceChangeSerializer(serializers.Serializer):
    category = serializers.ChoiceField(choices=Category.choices)
    channel = serializers.ChoiceField(
        choices=[
            (c, Channel(c).label) for c in (Channel.PUSH, Channel.EMAIL, Channel.WHATSAPP, Channel.TELEGRAM)
        ]
    )
    enabled = serializers.BooleanField()


class PreferenceChangesSerializer(serializers.Serializer):
    changes = PreferenceChangeSerializer(many=True)
