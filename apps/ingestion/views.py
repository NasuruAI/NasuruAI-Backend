"""Staff API for feeds (``can_moderate_listings``). Candidates never see raw
postings: only verified jobs (B9)."""

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import HasAdminPermission

from . import services
from .models import Feed, IngestionRun, RawPosting
from .serializers import FeedSerializer, IngestionRunSerializer, RawPostingSerializer


class _Moderation(APIView):
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_moderate_listings"


class StaffFeedViewSet(_Moderation, viewsets.ModelViewSet):
    serializer_class = FeedSerializer
    queryset = Feed.objects.all()
    filterset_fields = ("provider", "status", "is_active")
    search_fields = ("identifier", "employer_name")

    @extend_schema(request=None, responses={202: None})
    @action(detail=True, methods=["post"], url_path="poll-now")
    def poll_now(self, request, pk=None):
        feed = self.get_object()
        with transaction.atomic():
            enqueued = services.enqueue_poll(feed, owner=request.user, priority=3)
        return Response({"task_id": str(enqueued.id)}, status=status.HTTP_202_ACCEPTED)


class StaffPostingViewSet(
    _Moderation, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    serializer_class = RawPostingSerializer
    queryset = RawPosting.objects.select_related("feed")
    filterset_fields = ("feed", "salary_is_estimate")
    search_fields = ("title", "company")


class StaffIngestionRunViewSet(_Moderation, mixins.ListModelMixin, viewsets.GenericViewSet):
    serializer_class = IngestionRunSerializer
    queryset = IngestionRun.objects.select_related("feed")
    filterset_fields = ("feed", "status")
