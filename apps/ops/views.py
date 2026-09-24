"""The staff console's back end (staff-console.md): overview, ATS health, the
task queue and candidate support. Each is gated on a named AdminProfile flag."""

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasAdminPermission
from apps.candidates.models import Candidate

from . import services

_AI_FLAGS = ("can_research", "can_moderate_listings", "can_operate_ai", "can_support_candidates")


class AnyAiStaff(BasePermission):
    """The overview is for anyone on the Nasuru AI team."""

    def has_permission(self, request, view):
        user = request.user
        if not (user and user.is_authenticated and getattr(user, "is_agency_staff", False)):
            return False
        if user.role == user.Role.SUPERADMIN:
            return True
        profile = getattr(user, "admin_profile", None)
        return profile is not None and any(getattr(profile, flag, False) for flag in _AI_FLAGS)


class _Operate(APIView):
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_operate_ai"


class _Support(APIView):
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_support_candidates"


class OpsReplaySerializer(serializers.Serializer):
    ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=200)


class OpsReasonSerializer(serializers.Serializer):
    reason = serializers.CharField(min_length=10, max_length=500)


class OpsExtendSerializer(serializers.Serializer):
    days = serializers.IntegerField(min_value=1, max_value=90)
    reason = serializers.CharField(min_length=10, max_length=500)


class OverviewView(APIView):
    permission_classes = [AnyAiStaff]

    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response(services.overview())


class AtsHealthView(_Operate, APIView):
    @extend_schema(parameters=[OpenApiParameter("days", int)], responses={200: dict})
    def get(self, request):
        try:
            days = max(1, min(90, int(request.query_params.get("days", 30))))
        except ValueError:
            days = 30
        return Response({"ats": services.ats_health(days)})


class TaskQueueView(_Operate, APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response(services.queue_stats())


class TaskReplayView(_Operate, APIView):
    @extend_schema(request=OpsReplaySerializer, responses={200: dict})
    def post(self, request):
        body = OpsReplaySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return Response(services.replay(body.validated_data["ids"], request.user))


class CandidateSearchView(_Support, APIView):
    @extend_schema(
        operation_id="ai_staff_candidates_search",
        responses={200: dict},
        parameters=[OpenApiParameter("q", str, required=True, description="Email or phone")],
    )
    def get(self, request):
        found = services.find_candidates(request.query_params.get("q", ""))
        return Response(
            {
                "results": [
                    {"id": str(c.pk), "email": c.user.email, "name": c.user.get_full_name()} for c in found
                ]
            }
        )


class CandidateSupportView(_Support, APIView):
    @extend_schema(responses={200: dict})
    def get(self, request, candidate_id):
        return Response(
            services.candidate_summary(
                get_object_or_404(Candidate.objects.select_related("user"), pk=candidate_id)
            )
        )


class CandidateDocumentOpenView(_Support, APIView):
    """Opening a candidate's document needs a reason; it is logged and the candidate is told."""

    @extend_schema(request=OpsReasonSerializer, responses={(200, "application/octet-stream"): bytes})
    def post(self, request, candidate_id, document_id):
        body = OpsReasonSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = get_object_or_404(Candidate, pk=candidate_id)
        try:
            content, document = services.open_document(
                request.user, candidate, document_id, body.validated_data["reason"]
            )
        except candidate.documents.model.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.SupportError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        response = HttpResponse(content, content_type=document.content_type)
        response["Content-Disposition"] = f'inline; filename="{document.kind}-{document.pk}"'
        response["Cache-Control"] = "private, no-store"
        return response


class CandidateRecomputeView(_Support, APIView):
    @extend_schema(request=None, responses={202: None})
    def post(self, request, candidate_id):
        services.recompute(request.user, get_object_or_404(Candidate, pk=candidate_id))
        return Response(status=status.HTTP_202_ACCEPTED)


class CandidateExtendView(_Support, APIView):
    @extend_schema(request=OpsExtendSerializer, responses={200: dict})
    def post(self, request, candidate_id):
        body = OpsExtendSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            subscription = services.extend_subscription(
                request.user,
                get_object_or_404(Candidate, pk=candidate_id),
                body.validated_data["days"],
                body.validated_data["reason"],
            )
        except services.SupportError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"ends_at": subscription.ends_at})
