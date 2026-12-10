"""The journey API: the candidate's quests, XP, level and badges (web gamified
plan). Reading it awards any newly-completed milestones; the POST acknowledges
the "unlocked" celebration so it only shows once."""

from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.candidates import services as candidate_services

from . import services
from .serializers import JourneySerializer


class JourneyView(APIView):
    @extend_schema(responses={200: JourneySerializer})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response(services.state(candidate))


class JourneySeenView(APIView):
    @extend_schema(
        request=None,
        responses={200: inline_serializer("JourneySeen", {"cleared": serializers.IntegerField()})},
    )
    def post(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response({"cleared": services.mark_badges_seen(candidate)})
