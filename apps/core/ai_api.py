"""Endpoints that belong to the Nasuru AI API as a whole, not to one module."""

from django.conf import settings
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import llm

API_VERSION = "1"


class MetaView(APIView):
    """What a client needs before its first real call.

    The mobile app reads ``min_app_version`` to decide whether to show the
    forced-update screen, so an old client never talks to an API that can no
    longer serve it.
    """

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(
        responses=inline_serializer(
            "AiMeta",
            {
                "api_version": serializers.CharField(),
                "min_app_version": serializers.CharField(),
                "llm_enabled": serializers.BooleanField(),
            },
        )
    )
    def get(self, request):
        return Response(
            {
                "api_version": API_VERSION,
                "min_app_version": getattr(settings, "AI_MIN_APP_VERSION", "1.0.0"),
                "llm_enabled": llm.is_enabled(),
            }
        )
