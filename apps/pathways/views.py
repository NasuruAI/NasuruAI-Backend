"""The plan screen (ui/web.md §5), the family share view, and route costs for researchers."""

from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema, inline_serializer
from rest_framework import serializers, status, viewsets
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from apps.candidates import services as candidate_services
from apps.core.idempotency import idempotent
from apps.sources.views import ResearchPermission

from . import services
from .models import CandidatePlan, RouteCost, ShareLink, Todo
from .serializers import (
    AddTodoSerializer,
    ChoosePlanSerializer,
    RouteCostSerializer,
    TodoSerializer,
    TodoUpdateSerializer,
)


def _error(exc: services.PlanError, http_status: int, **extra) -> Response:
    return Response({"detail": str(exc), "code": exc.code, **extra}, status=http_status)


class PathwaysView(APIView):
    """Ranked pathways for the active destination (or ``?country=``)."""

    @extend_schema(
        parameters=[
            OpenApiParameter("country", str),
            OpenApiParameter("all", bool, description="Every pathway, not just the top three."),
        ],
        responses={200: dict},
    )
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        country = (request.query_params.get("country") or "").upper() or None
        try:
            pathways = services.build_pathways(candidate, country)
        except services.NoDestination as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        if request.query_params.get("all") not in ("1", "true"):
            pathways = pathways[: services.MAX_SHOWN]
        return Response({"pathways": [p.as_dict() for p in pathways]})


class PlanView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        plan = CandidatePlan.objects.filter(candidate=candidate).first()
        if plan is None:
            # To-dos the candidate added still show before a plan is chosen.
            todos = TodoSerializer(candidate.todos.select_related("route"), many=True).data
            return Response({"plan": None, "todos": todos, "share": None})
        pathway = services.plan_pathway(candidate)
        if pathway is not None:
            with transaction.atomic():
                services.sync_todos(candidate, pathway)
        link = ShareLink.objects.filter(candidate=candidate, revoked_at__isnull=True).first()
        return Response(
            {
                "plan": {
                    "codes": plan.steps,
                    "chosen_at": plan.chosen_at,
                    "pathway": pathway.as_dict() if pathway else None,
                    # The chosen routes no longer form an open pathway (a rule or
                    # the profile changed): say so, and let the candidate re-plan.
                    "needs_replanning": pathway is None,
                },
                "todos": TodoSerializer(candidate.todos.select_related("route"), many=True).data,
                "share": {"token": link.token, "created_at": link.created_at, "views": link.view_count}
                if link
                else None,
            }
        )

    @extend_schema(request=ChoosePlanSerializer, responses={200: dict})
    @idempotent()
    def post(self, request):
        body = ChoosePlanSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            plan = services.choose(candidate, body.validated_data["codes"])
        except services.NoDestination as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        except services.InvalidPathway as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response({"codes": plan.steps, "chosen_at": plan.chosen_at})


class TodoListView(APIView):
    """Add a to-do yourself: a gap from a route outside your plan, or a points
    what-if ("Add this improvement to my plan")."""

    @extend_schema(request=AddTodoSerializer, responses={201: TodoSerializer, 200: TodoSerializer})
    @idempotent()
    def post(self, request):
        body = AddTodoSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            todo, created = services.add_todo(
                candidate,
                key=data["key"],
                title=data["title"],
                detail=data["detail"],
                route_code=data["route"],
            )
        except services.InvalidPathway as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(
            TodoSerializer(todo).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
        )


class TodoView(APIView):
    @extend_schema(request=TodoUpdateSerializer, responses=TodoSerializer)
    def patch(self, request, todo_id):
        body = TodoUpdateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = candidate_services.get_or_create_candidate(request.user)
        data = body.validated_data
        try:
            todo = services.set_todo(
                candidate,
                todo_id,
                data["version"],
                data["done"],
                confirmed_via=data.get("confirmed_via", ""),
                evidence_document_id=data.get("evidence_document"),
                evidence_note=data.get("evidence_note", ""),
            )
        except Todo.DoesNotExist:
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        except services.InvalidEvidence as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        except services.TodoConflict as exc:
            return _error(exc, status.HTTP_409_CONFLICT, current=TodoSerializer(exc.todo).data)
        return Response(TodoSerializer(todo).data)


class ShareLinkView(APIView):
    @extend_schema(request=None, responses={201: dict})
    def post(self, request):
        link = services.create_share_link(candidate_services.get_or_create_candidate(request.user))
        return Response({"token": link.token, "created_at": link.created_at}, status=status.HTTP_201_CREATED)

    @extend_schema(responses={204: None})
    def delete(self, request):
        services.revoke_share_links(candidate_services.get_or_create_candidate(request.user))
        return Response(status=status.HTTP_204_NO_CONTENT)


class SharedPlanView(APIView):
    """Public, no login: what a parent or sponsor sees through the link."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AnonRateThrottle]

    @extend_schema(
        responses=inline_serializer(
            "SharedPlan",
            {
                "shared_by": serializers.CharField(),
                "plan": serializers.DictField(allow_null=True),
                "progress": serializers.DictField(),
            },
        )
    )
    def get(self, request, token):
        view = services.shared_view(token)
        if view is None:
            return Response(
                {"detail": "This link has been revoked or never existed.", "code": "not_found"}, status=404
            )
        return Response(view)


class StaffRouteCostViewSet(viewsets.ModelViewSet):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"
    serializer_class = RouteCostSerializer
    queryset = RouteCost.objects.select_related("route", "source")
    filterset_fields = ("route", "category")
