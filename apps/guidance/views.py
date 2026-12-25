"""Guidance for candidates, and its data for researchers (``can_research``)."""

from datetime import date

from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.candidates import services as candidate_services
from apps.core.idempotency import idempotent
from apps.rules.models import Route
from apps.sources.views import ResearchPermission

from . import services
from .models import (
    ArrivalItem,
    ChecklistItem,
    CredentialGuide,
    CredentialRequest,
    GuideAnswer,
    HelpConversation,
    PortalFee,
)
from .serializers import (
    GuideAnswerSerializer,
    GuideArrivalDoneSerializer,
    GuideArrivalItemSerializer,
    GuideChecklistItemSerializer,
    GuideCredentialGuideSerializer,
    GuideCredentialRequestSerializer,
    GuideCredentialUpdateSerializer,
    GuidePortalFeeSerializer,
    GuideQuestionSerializer,
    HelpConversationSerializer,
    HelpMessageInputSerializer,
)


def _candidate(request):
    return candidate_services.get_or_create_candidate(request.user)


def _error(exc: services.GuidanceError) -> Response:
    return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)


class AskView(APIView):
    """Ask about a route; answered only from its official pages, with quotes (M5-8)."""

    throttle_scope = "guide_ask"

    @extend_schema(
        request=GuideQuestionSerializer, responses={202: GuideAnswerSerializer, 200: GuideAnswerSerializer}
    )
    @idempotent()
    def post(self, request):
        body = GuideQuestionSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        route = get_object_or_404(Route, code=body.validated_data["route"], is_active=True)
        try:
            answer, fresh = services.ask_question(route, body.validated_data["question"], owner=request.user)
        except services.GuidanceError as exc:
            return _error(exc)
        data = {**GuideAnswerSerializer(answer).data, "disclaimer": services.DISCLAIMER}
        return Response(data, status=status.HTTP_202_ACCEPTED if fresh else status.HTTP_200_OK)


class AnswerView(APIView):
    @extend_schema(responses=GuideAnswerSerializer)
    def get(self, request, answer_id):
        answer = get_object_or_404(GuideAnswer.objects.select_related("route"), pk=answer_id)
        if services.settle_stuck_answer(answer):
            answer.refresh_from_db()
        return Response({**GuideAnswerSerializer(answer).data, "disclaimer": services.DISCLAIMER})


class ChecklistView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request, route_code):
        route = get_object_or_404(Route, code=route_code, is_active=True)
        items = services.checklist(_candidate(request), route)
        done = sum(item["status"] == "done" for item in items)
        return Response(
            {"route": route.code, "name": route.name, "done": done, "total": len(items), "items": items}
        )


class FeesView(APIView):
    @extend_schema(parameters=[OpenApiParameter("country", str, required=True)], responses={200: dict})
    def get(self, request):
        country = (request.query_params.get("country") or "").upper()
        return Response({"country": country, "fees": services.fees(country)})


class CredentialGuideSearchView(APIView):
    @extend_schema(
        parameters=[OpenApiParameter("q", str, required=True)],
        responses=GuideCredentialGuideSerializer(many=True),
    )
    def get(self, request):
        return Response(
            GuideCredentialGuideSerializer(
                services.find_guides(request.query_params.get("q", "")), many=True
            ).data
        )


class CredentialLetterView(APIView):
    @extend_schema(parameters=[OpenApiParameter("recipient", str)], responses={200: dict})
    def get(self, request, guide_id):
        guide = get_object_or_404(CredentialGuide, pk=guide_id)
        return Response(
            {
                "letter": services.request_letter(
                    _candidate(request), guide, request.query_params.get("recipient", "")
                )
            }
        )


class CredentialRequestListView(APIView):
    @extend_schema(responses=GuideCredentialRequestSerializer(many=True))
    def get(self, request):
        return Response(
            GuideCredentialRequestSerializer(_candidate(request).credential_requests.all(), many=True).data
        )

    @extend_schema(
        request=GuideCredentialRequestSerializer, responses={201: GuideCredentialRequestSerializer}
    )
    def post(self, request):
        body = GuideCredentialRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        created = body.save(candidate=_candidate(request))
        return Response(GuideCredentialRequestSerializer(created).data, status=status.HTTP_201_CREATED)


class CredentialRequestView(APIView):
    @extend_schema(request=GuideCredentialUpdateSerializer, responses=GuideCredentialRequestSerializer)
    def patch(self, request, request_id):
        body = GuideCredentialUpdateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        changes = dict(body.validated_data)
        version = changes.pop("version")
        try:
            updated = services.update_request(_candidate(request), request_id, version=version, **changes)
        except CredentialRequest.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.GuidanceError as exc:
            return Response({"detail": str(exc), "code": "version_conflict"}, status=status.HTTP_409_CONFLICT)
        return Response(GuideCredentialRequestSerializer(updated).data)


class ArrivalView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("country", str, required=True),
            OpenApiParameter("city", str),
            OpenApiParameter("arrived_on", str, description="YYYY-MM-DD"),
        ],
        responses={200: dict},
    )
    def get(self, request):
        params = request.query_params
        arrived = None
        if params.get("arrived_on"):
            try:
                arrived = date.fromisoformat(params["arrived_on"])
            except ValueError:
                return Response(
                    {"detail": "Use YYYY-MM-DD.", "code": "bad_date"}, status=status.HTTP_400_BAD_REQUEST
                )
        items = services.arrival(
            _candidate(request), (params.get("country") or "").upper(), params.get("city", ""), arrived
        )
        return Response({"items": items})


class ArrivalItemView(APIView):
    @extend_schema(request=GuideArrivalDoneSerializer, responses={204: None})
    def put(self, request, item_id):
        body = GuideArrivalDoneSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        get_object_or_404(ArrivalItem, pk=item_id)
        with transaction.atomic():
            services.set_arrival_done(_candidate(request), item_id, body.validated_data["done"])
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Researchers --------------------------------------------------------------------------------


class _Research(APIView):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"


class StaffChecklistItemViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = GuideChecklistItemSerializer
    queryset = ChecklistItem.objects.select_related("source")
    filterset_fields = ("route",)


class StaffPortalFeeViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = GuidePortalFeeSerializer
    queryset = PortalFee.objects.select_related("source")
    filterset_fields = ("country",)


class StaffCredentialGuideViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = GuideCredentialGuideSerializer
    queryset = CredentialGuide.objects.select_related("source")
    search_fields = ("institution",)


class StaffArrivalItemViewSet(_Research, viewsets.ModelViewSet):
    serializer_class = GuideArrivalItemSerializer
    queryset = ArrivalItem.objects.select_related("source")
    filterset_fields = ("country", "category")


def _help_conversation(request, conversation_id):
    return get_object_or_404(
        HelpConversation.objects.prefetch_related("messages"), pk=conversation_id, user=request.user
    )


class HelpMessageView(APIView):
    """Send a message to the help assistant. Answers come only from the official
    pages and Nasuru's help pages; asking for a person returns the WhatsApp offer."""

    throttle_scope = "help_ask"

    @extend_schema(
        request=HelpMessageInputSerializer,
        responses={202: HelpConversationSerializer, 200: HelpConversationSerializer},
    )
    @idempotent()
    def post(self, request):
        body = HelpMessageInputSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            conversation = services.send_help_message(
                request.user,
                body.validated_data["message"],
                conversation_id=body.validated_data.get("conversation"),
                route=body.validated_data.get("route") or "",
            )
        except services.GuidanceError as exc:
            return _error(exc)
        data = HelpConversationSerializer(_help_conversation(request, conversation.pk)).data
        return Response(data, status=status.HTTP_202_ACCEPTED if data["answering"] else status.HTTP_200_OK)


class HelpConversationView(APIView):
    @extend_schema(responses=HelpConversationSerializer)
    def get(self, request, conversation_id):
        conversation = _help_conversation(request, conversation_id)
        if services.settle_stuck_replies(conversation):
            conversation = _help_conversation(request, conversation_id)
        return Response(HelpConversationSerializer(conversation).data)
