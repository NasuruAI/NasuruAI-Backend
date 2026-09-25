"""Serializers for the operations staff API (apps.ops.views)."""

from rest_framework import serializers


class OpsReplaySerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=200)


class OpsReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=10, max_length=500)


class OpsExtendSerializer(serializers.Serializer):
    days = serializers.IntegerField(min_value=1, max_value=90)
    reason = serializers.CharField(min_length=10, max_length=500)
