"""The application board (US-503): cards by state, moves with version checks."""

from django.db.models import Prefetch
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.candidates import services as candidate_services
from apps.catalogue.models import Intake
from apps.core.idempotency import idempotent
from apps.jobs.models import Job
from apps.schools.models import Programme

from . import ics, inbox, services
from .models import Application, InboxConnection, State, Suggestion
from .serializers import (
    CardDetailSerializer,
    CardSerializer,
    CreateCardSerializer,
    InboxAuthorizationSerializer,
    InboxCallbackSerializer,
    InboxConnectionSerializer,
    InboxSyncResultSerializer,
    MoveSerializer,
    MyDeadlinesSerializer,
    NotesSerializer,
)


def _candidate(request):
    return candidate_services.get_or_create_candidate(request.user)


def _conflict(exc: services.Conflict) -> Response:
    return Response(
        {"detail": str(exc), "code": exc.code, "current": CardSerializer(exc.current).data},
        status=status.HTTP_409_CONFLICT,
    )


def _error(exc: services.TrackingError) -> Response:
    return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)


class BoardView(APIView):
    @extend_schema(operation_id="ai_board_list", responses={200: dict})
    def get(self, request):
        cards = (
            Application.objects.filter(candidate=_candidate(request), archived=False)
            .select_related("intake")
            .prefetch_related(
                Prefetch(
                    "suggestions",
                    queryset=Suggestion.objects.filter(status=Suggestion.Status.PENDING),
                    to_attr="pending_suggestions",
                )
            )
        )
        columns: dict[str, list] = {state: [] for state in State.values}
        for card in cards:
            columns[card.state].append(CardSerializer(card).data)
        return Response(
            {"columns": [{"state": s, "label": State(s).label, "cards": columns[s]} for s in State.values]}
        )

    @extend_schema(request=CreateCardSerializer, responses={201: CardSerializer, 200: CardSerializer})
    @idempotent()
    def post(self, request):
        body = CreateCardSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        job = (
            get_object_or_404(Job.objects.select_related("employer"), pk=data["job"]) if data["job"] else None
        )
        programme = (
            get_object_or_404(Programme.objects.select_related("school__country"), pk=data["programme"])
            if data["programme"]
            else None
        )
        intake = get_object_or_404(Intake, pk=data["intake"]) if data["intake"] else None
        try:
            card, created = services.create_card(
                _candidate(request), job=job, programme=programme, intake=intake
            )
        except services.TrackingError as exc:
            return _error(exc)
        return Response(
            CardSerializer(card).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class CardView(APIView):
    @extend_schema(responses=CardDetailSerializer)
    def get(self, request, card_id):
        card = get_object_or_404(
            Application.objects.select_related("intake"), pk=card_id, candidate=_candidate(request)
        )
        return Response(CardDetailSerializer(card).data)

    @extend_schema(request=NotesSerializer, responses=CardSerializer)
    def patch(self, request, card_id):
        body = NotesSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            card = services.edit_notes(
                _candidate(request), card_id, body.validated_data["notes"], body.validated_data["version"]
            )
        except Application.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.Conflict as exc:
            return _conflict(exc)
        return Response(CardSerializer(card).data)

    @extend_schema(responses={204: None})
    def delete(self, request, card_id):
        services.archive(_candidate(request), card_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class MoveView(APIView):
    @extend_schema(request=MoveSerializer, responses={200: CardSerializer, 409: dict})
    def post(self, request, card_id):
        body = MoveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            card = services.move(
                _candidate(request),
                card_id,
                data["to"],
                data["version"],
                note=data["note"],
                visa_outcome=data["visa_outcome"],
            )
        except Application.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.Conflict as exc:
            return _conflict(exc)
        except services.TrackingError as exc:
            return _error(exc)
        return Response(CardSerializer(card).data)


class SuggestionView(APIView):
    @extend_schema(request=None, responses={200: CardSerializer, 409: dict})
    def post(self, request, card_id, suggestion_id, decision):
        candidate = _candidate(request)
        if decision == "dismiss":
            services.dismiss(candidate, suggestion_id)
            return Response(status=status.HTTP_204_NO_CONTENT)
        try:
            card = services.accept(candidate, suggestion_id)
        except Suggestion.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except services.Conflict as exc:
            return _conflict(exc)
        except services.TrackingError as exc:
            return _error(exc)
        return Response(CardSerializer(card).data)


# ---------------------------------------------------------------------------
# Inbox connection (US-504)
# ---------------------------------------------------------------------------


def _inbox_error(error: inbox.InboxError) -> Response:
    code = (
        status.HTTP_503_SERVICE_UNAVAILABLE if error.code == "not_configured" else status.HTTP_400_BAD_REQUEST
    )
    return Response({"detail": str(error), "code": error.code}, status=code)


class InboxView(APIView):
    """The read-only mailbox link. Emails only ever become suggestions."""

    @extend_schema(operation_id="ai_inbox_get", responses={200: InboxConnectionSerializer})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        connection = InboxConnection.objects.filter(candidate=candidate).first()
        if connection is None:
            return Response({"detail": "No inbox connected.", "code": "not_connected"}, status=404)
        return Response(InboxConnectionSerializer(connection).data)

    @extend_schema(operation_id="ai_inbox_disconnect", responses={204: None})
    def delete(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        inbox.disconnect(candidate)
        return Response(status=status.HTTP_204_NO_CONTENT)


class InboxConnectView(APIView):
    @extend_schema(
        operation_id="ai_inbox_connect", request=None, responses={200: InboxAuthorizationSerializer}
    )
    def post(self, request):
        try:
            url = inbox.authorization_url(request.user)
        except inbox.InboxError as error:
            return _inbox_error(error)
        return Response({"authorization_url": url})


class InboxCallbackView(APIView):
    @extend_schema(
        operation_id="ai_inbox_callback",
        request=InboxCallbackSerializer,
        responses={201: InboxConnectionSerializer},
    )
    def post(self, request):
        serializer = InboxCallbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            connection = inbox.connect(candidate, **serializer.validated_data)
        except inbox.InboxError as error:
            return _inbox_error(error)
        return Response(InboxConnectionSerializer(connection).data, status=status.HTTP_201_CREATED)


class InboxSyncView(APIView):
    throttle_scope = "inbox_sync"

    @extend_schema(operation_id="ai_inbox_sync", request=None, responses={200: InboxSyncResultSerializer})
    def post(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        connection = get_object_or_404(InboxConnection, candidate=candidate)
        return Response({"suggestions": inbox.sync(connection)})


class MyDeadlinesView(APIView):
    """Every deadline on the candidate's own board (web.md §10.4), soonest
    first. `?type=` narrows it (only "application" exists today)."""

    @extend_schema(
        operation_id="ai_deadlines_list",
        parameters=[OpenApiParameter("type", str, description='Only "application" exists today.')],
        responses={200: MyDeadlinesSerializer},
    )
    def get(self, request):
        candidate = _candidate(request)
        deadlines = services.deadlines_for(candidate)
        wanted = request.query_params.get("type")
        if wanted:
            deadlines = [d for d in deadlines if d["type"] == wanted]
        return Response({"results": deadlines})


class MyDeadlinesIcsView(APIView):
    """The same deadlines as a calendar feed ("Add to calendar", web.md §10.4)."""

    @extend_schema(responses={(200, "text/calendar"): str})
    def get(self, request):
        candidate = _candidate(request)
        response = HttpResponse(ics.build(services.deadlines_for(candidate)), content_type="text/calendar")
        response["Content-Disposition"] = 'attachment; filename="nasuru-deadlines.ics"'
        return response
