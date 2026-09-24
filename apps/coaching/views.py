"""Interview practice for candidates (US-505), question sets for researchers."""

from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.billing import services as billing
from apps.candidates import services as candidate_services
from apps.core.idempotency import idempotent
from apps.jobs import services as job_services
from apps.rules.models import Route
from apps.sources.views import ResearchPermission

from . import services
from .models import QuestionSet, Session
from .serializers import (
    CoachingAnswerSerializer,
    CoachingAttemptSerializer,
    CoachingQuestionSetSerializer,
    CoachingSessionSerializer,
    CoachingStartSerializer,
)


def _candidate(request):
    return candidate_services.get_or_create_candidate(request.user)


class SessionListView(APIView):
    @extend_schema(responses=CoachingSessionSerializer(many=True))
    def get(self, request):
        sessions = (
            _candidate(request)
            .coaching_sessions.select_related("job", "route")
            .prefetch_related("attempts")[:30]
        )
        return Response(CoachingSessionSerializer(sessions, many=True).data)

    @extend_schema(request=CoachingStartSerializer, responses={202: CoachingSessionSerializer})
    @idempotent()
    def post(self, request):
        body = CoachingStartSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        job = (
            get_object_or_404(job_services.listing_queryset(include_caution=True), pk=data["job"])
            if data["job"]
            else None
        )
        route = get_object_or_404(Route, code=data["route"], is_active=True) if data["route"] else None
        try:
            session = services.start(
                _candidate(request), kind=data["kind"], job=job, route=route, owner=request.user
            )
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        except services.CoachingError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CoachingSessionSerializer(session).data, status=status.HTTP_202_ACCEPTED)


class SessionView(APIView):
    @extend_schema(responses=CoachingSessionSerializer)
    def get(self, request, session_id):
        session = get_object_or_404(
            Session.objects.prefetch_related("attempts"), pk=session_id, candidate=_candidate(request)
        )
        return Response(CoachingSessionSerializer(session).data)


class AnswerView(APIView):
    throttle_scope = "coaching_answer"

    @extend_schema(request=CoachingAnswerSerializer, responses={202: CoachingAttemptSerializer})
    def post(self, request, session_id):
        body = CoachingAnswerSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            attempt = services.submit(
                _candidate(request), session_id, owner=request.user, **body.validated_data
            )
        except Session.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.CoachingError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CoachingAttemptSerializer(attempt).data, status=status.HTTP_202_ACCEPTED)


class StaffQuestionSetViewSet(viewsets.ModelViewSet):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"
    serializer_class = CoachingQuestionSetSerializer
    queryset = QuestionSet.objects.select_related("source")
    filterset_fields = ("kind", "country", "is_active")
