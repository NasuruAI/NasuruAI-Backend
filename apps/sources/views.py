"""Public provenance endpoints, and the researcher's side of the freshness workflow."""

from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasAdminPermission
from apps.taskq import api as taskq

from . import fx, services
from .models import Fact, FxRate, ReviewItem, Source
from .serializers import (
    ConversionResultSerializer,
    ConversionSerializer,
    FactSerializer,
    FreshnessLogSerializer,
    FreshnessRowSerializer,
    FxRateSerializer,
    PublicFactSerializer,
    PublicSourceSerializer,
    ResolveSerializer,
    ReviewItemSerializer,
    SourceSerializer,
    VerifySerializer,
)

# --- Public ------------------------------------------------------------------


class PublicSourceView(APIView):
    """What a SourceLine links to. Public: evidence is not behind a login."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=PublicSourceSerializer)
    def get(self, request, source_id):
        source = get_object_or_404(Source, pk=source_id, is_active=True)
        return Response(PublicSourceSerializer(source).data)


class PublicFactView(APIView):
    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=PublicFactSerializer)
    def get(self, request, key):
        fact = get_object_or_404(Fact.objects.select_related("source"), key=key, source__is_active=True)
        return Response(PublicFactSerializer(fact).data)


class FreshnessView(APIView):
    """The live numbers on the public trust page (web.md §2 ``/trust``)."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(
        parameters=[OpenApiParameter("country", str, description="ISO code; omit for all.")],
        responses=FreshnessRowSerializer(many=True),
    )
    def get(self, request):
        country = (request.query_params.get("country") or "").upper() or None
        return Response(FreshnessRowSerializer(services.freshness_report(country), many=True).data)


class ConvertView(APIView):
    """Foreign amount → naira, with the rate's own provenance (principles B4)."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(parameters=[ConversionSerializer], responses=ConversionResultSerializer)
    def get(self, request):
        params = ConversionSerializer(data=request.query_params)
        params.is_valid(raise_exception=True)
        data = params.validated_data
        try:
            converted = fx.convert(data["amount"], data["currency"], data["quote"], data.get("kind"))
        except fx.NoRate as exc:
            return Response({"detail": str(exc), "code": "no_rate"}, status=status.HTTP_404_NOT_FOUND)
        except ValueError as exc:
            return Response({"detail": str(exc), "code": "same_currency"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(converted.as_dict())


# --- Staff: researchers ------------------------------------------------------


class ResearchPermission(HasAdminPermission):
    """Staff with ``can_research`` (or superadmins)."""


class _ResearchMixin(APIView):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"


class StaffSourceViewSet(_ResearchMixin, viewsets.ModelViewSet):
    serializer_class = SourceSerializer
    filterset_fields = ("country", "status", "kind", "is_active")
    search_fields = ("name", "url", "publisher")
    ordering_fields = ("name", "last_fetched_at", "last_verified_at")

    def get_queryset(self):
        return Source.objects.annotate(
            open_reviews=Count("review_items", filter=Q(review_items__status=ReviewItem.Status.OPEN))
        ).order_by("country", "name")

    def destroy(self, request, *args, **kwargs):
        # Facts point at sources with PROTECT; retiring is the supported path.
        source = self.get_object()
        source.is_active = False
        source.save(update_fields=["is_active", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=VerifySerializer, responses={200: None})
    @action(detail=True, methods=["post"])
    def verify(self, request, pk=None):
        body = VerifySerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            reverified = services.verify_source(pk, user=request.user, note=body.validated_data["note"])
        except services.ReviewConflict as exc:
            return Response({"detail": str(exc), "code": "open_review"}, status=status.HTTP_409_CONFLICT)
        return Response({"facts_reverified": reverified})

    @extend_schema(request=None, responses={202: None})
    @action(detail=True, methods=["post"], url_path="check-now")
    def check_now(self, request, pk=None):
        source = self.get_object()
        with transaction.atomic():
            enqueued = taskq.enqueue(
                "sources.check",
                {"source_id": str(source.pk)},
                singleflight_key=f"sources.check:{source.pk}",
                owner=request.user,
                subject=f"source:{source.pk}",
                priority=3,
            )
        return Response({"task_id": str(enqueued.id)}, status=status.HTTP_202_ACCEPTED)

    @extend_schema(responses=FreshnessLogSerializer(many=True))
    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        source = self.get_object()
        entries = source.freshness_log.select_related("actor")[:100]
        return Response(FreshnessLogSerializer(entries, many=True).data)


class StaffReviewItemViewSet(
    _ResearchMixin, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    """The researcher's home screen (ui/staff-console.md §3)."""

    serializer_class = ReviewItemSerializer
    filterset_fields = ("status", "kind", "source__country")

    def get_queryset(self):
        queryset = ReviewItem.objects.select_related("source", "resolved_by")
        if self.request.query_params.get("overdue") in ("1", "true"):
            queryset = queryset.filter(status=ReviewItem.Status.OPEN, due_at__lt=timezone.now())
        return queryset.order_by("status", "due_at")

    @extend_schema(request=ResolveSerializer, responses=ReviewItemSerializer)
    @action(detail=True, methods=["post"])
    def resolve(self, request, pk=None):
        body = ResolveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        get_object_or_404(ReviewItem, pk=pk)
        try:
            item = services.resolve(pk, user=request.user, **body.validated_data)
        except services.ReviewConflict:
            return Response(
                {"detail": "Someone already resolved this item.", "code": "already_resolved"},
                status=status.HTTP_409_CONFLICT,
            )
        return Response(ReviewItemSerializer(item).data)


class StaffFreshnessView(APIView):
    permission_classes = [ResearchPermission]
    required_admin_permission = "can_research"

    @extend_schema(responses=FreshnessRowSerializer(many=True))
    def get(self, request):
        return Response(FreshnessRowSerializer(services.freshness_report(), many=True).data)


class StaffFxRateViewSet(_ResearchMixin, viewsets.ModelViewSet):
    serializer_class = FxRateSerializer
    queryset = FxRate.objects.select_related("source").order_by("-as_of", "base")
    filterset_fields = ("base", "quote", "kind")


class StaffFactViewSet(_ResearchMixin, viewsets.ModelViewSet):
    serializer_class = FactSerializer
    queryset = Fact.objects.select_related("source").order_by("key")
    filterset_fields = ("country",)
    search_fields = ("key", "label")
