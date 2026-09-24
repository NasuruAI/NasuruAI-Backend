"""Verified jobs, the offer checker and scam reports for candidates; moderation
for staff (``can_moderate_listings``).

A candidate sees only jobs that passed verification (trust 60+), or caution
jobs when they ask for them. What was hidden is counted and said, never
silently dropped (principle A5).
"""

from django.contrib.postgres.search import TrigramSimilarity
from django.db import transaction
from django.db.models import Count, Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import mixins, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.accounts.permissions import HasAdminPermission
from apps.candidates import services as candidate_services
from apps.candidates.models import DESTINATIONS
from apps.core.idempotency import idempotent

from . import alerts, fit, scams, services
from .models import Employer, Job, JobAlertSent, JobCheck, OfferCheck, SavedJob, ScamReport
from .normalize import normalize_title
from .serializers import (
    EmployerSerializer,
    JobAlertSentSerializer,
    JobAlertSettingsSerializer,
    JobDetailSerializer,
    JobSerializer,
    ModerationNoteSerializer,
    MyReportSerializer,
    OfferCheckCreateSerializer,
    OfferCheckSerializer,
    PublicScamSerializer,
    ReportSerializer,
    ReviewSerializer,
    StaffJobSerializer,
    StaffScamReportSerializer,
)

#: Fit is computed in Python, so a search scores at most this many jobs (the
#: most trusted, most recent first) before ranking.
MAX_SCORED = 500


def _with_checks(jobs):
    return jobs.prefetch_related(Prefetch("checks", queryset=JobCheck.objects.order_by("kind")))


def _fitted(job: Job, result: fit.Fit, saved: set, *, detail: bool = False) -> dict:
    data = (JobDetailSerializer if detail else JobSerializer)(job).data
    data["fit"] = {"score": result.score, "reasons": result.reasons}
    data["saved"] = job.pk in saved
    return data


def _country(request, candidate) -> str | None:
    country = (request.query_params.get("country") or "").upper()
    if country:
        return country if country in DESTINATIONS else None
    active = candidate_services.active_destination(candidate)
    return active.country if active else None


class JobListView(APIView):
    @extend_schema(
        operation_id="ai_jobs_list",
        parameters=[
            OpenApiParameter("country", str, description="Defaults to the active destination."),
            OpenApiParameter("q", str, description="Words in the job title."),
            OpenApiParameter("remote", bool),
            OpenApiParameter("include_caution", bool, description="Also show caution jobs (trust 40–59)."),
            OpenApiParameter("sort", str, enum=["fit", "recent", "trust"]),
            OpenApiParameter("page", int),
        ],
        responses={200: dict},
    )
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        country = _country(request, candidate)
        if country is None:
            return Response(
                {"detail": "Choose a destination first, or pass ?country=.", "code": "no_destination"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        params = request.query_params
        include_caution = params.get("include_caution") in ("1", "true")
        jobs = services.listing_queryset(country, include_caution=include_caution)
        query = (params.get("q") or "").strip()
        if query:
            words = normalize_title(query)
            jobs = jobs.annotate(similarity=TrigramSimilarity("normalized_title", words)).filter(
                Q(normalized_title__icontains=words) | Q(similarity__gte=0.3)
            )
        if params.get("remote") in ("1", "true"):
            jobs = jobs.filter(remote=True)

        jobs = list(_with_checks(jobs).order_by("-trust_score", "-posted_at")[:MAX_SCORED])
        profile = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
        scored, excluded = [], {"german": 0}
        for job in jobs:
            result = fit.compute(job, profile)
            if result.excluded:
                excluded[result.excluded] += 1
            else:
                scored.append((job, result))
        sort = params.get("sort") or "fit"
        if sort == "recent":
            scored.sort(key=lambda pair: pair[0].posted_at or pair[0].first_seen_at, reverse=True)
        elif sort == "trust":
            scored.sort(key=lambda pair: (pair[0].trust_score or 0, pair[1].score), reverse=True)
        else:
            scored.sort(key=lambda pair: (pair[1].score, pair[0].trust_score or 0), reverse=True)

        try:
            page = max(1, int(params.get("page") or 1))
        except ValueError:
            page = 1
        size = 25
        window = scored[(page - 1) * size : page * size]
        saved = set(
            SavedJob.objects.filter(candidate=candidate, job__in=[job for job, _ in window]).values_list(
                "job_id", flat=True
            )
        )

        not_shown = Job.objects.filter(country=country, closed_at__isnull=True).aggregate(
            failed=Count(
                "pk",
                filter=Q(trust_band=Job.Band.HIDDEN)
                | Q(employer__is_blocked=True)
                | Q(hidden_by_moderator=True),
            ),
            caution=Count(
                "pk",
                filter=Q(trust_band=Job.Band.CAUTION, employer__is_blocked=False, hidden_by_moderator=False),
            ),
            unchecked=Count("pk", filter=Q(trust_band=Job.Band.UNCHECKED)),
        )
        return Response(
            {
                "country": country,
                "count": len(scored),
                "page": page,
                "page_size": size,
                "results": [_fitted(job, result, saved) for job, result in window],
                "not_shown": {
                    "failed_verification": not_shown["failed"],
                    "caution": 0 if include_caution else not_shown["caution"],
                    "being_checked": not_shown["unchecked"],
                    "needs_german": excluded["german"],
                },
                "explanation": _explain(not_shown, excluded, include_caution),
            }
        )


def _explain(not_shown: dict, excluded: dict, include_caution: bool) -> str:
    parts = []
    if not_shown["failed"]:
        parts.append(f"{not_shown['failed']} failed our checks")
    if not_shown["caution"] and not include_caution:
        parts.append(f"{not_shown['caution']} are marked caution (show them with the caution toggle)")
    if excluded["german"]:
        parts.append(f"{excluded['german']} need German at B2 or above")
    if not_shown["unchecked"]:
        parts.append(f"{not_shown['unchecked']} are still being checked")
    return ("Not shown: " + "; ".join(parts) + ".") if parts else ""


def _candidate_job(job_id):
    jobs = services.listing_queryset(include_caution=True)
    return get_object_or_404(_with_checks(jobs), pk=job_id)


class JobDetailView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request, job_id):
        candidate = candidate_services.get_or_create_candidate(request.user)
        job = _candidate_job(job_id)
        profile = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
        result = fit.compute(job, profile)
        saved = set(SavedJob.objects.filter(candidate=candidate, job=job).values_list("job_id", flat=True))
        data = _fitted(job, result, saved, detail=True)
        data["fit"]["excluded"] = result.excluded
        return Response(data)


class SaveJobView(APIView):
    @extend_schema(request=None, responses={201: None, 200: None})
    def post(self, request, job_id):
        candidate = candidate_services.get_or_create_candidate(request.user)
        job = _candidate_job(job_id)
        _, created = SavedJob.objects.get_or_create(candidate=candidate, job=job)
        return Response({"saved": True}, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK)

    @extend_schema(responses={204: None})
    def delete(self, request, job_id):
        candidate = candidate_services.get_or_create_candidate(request.user)
        SavedJob.objects.filter(candidate=candidate, job_id=job_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SavedJobsView(APIView):
    """Saved jobs stay listed after they close or lose trust, marked so."""

    @extend_schema(responses={200: dict})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        saves = SavedJob.objects.filter(candidate=candidate).select_related("job__employer")
        results = []
        for save in saves:
            data = JobSerializer(save.job).data
            data["saved_at"] = save.created_at
            data["available"] = save.job.closed_at is None and save.job.visible
            data["closed"] = save.job.closed_at is not None
            results.append(data)
        return Response({"results": results})


# ---------------------------------------------------------------------------
# Staff
# ---------------------------------------------------------------------------


class _Moderation(APIView):
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_moderate_listings"


class StaffEmployerViewSet(
    _Moderation,
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.UpdateModelMixin,
    viewsets.GenericViewSet,
):
    serializer_class = EmployerSerializer
    queryset = Employer.objects.annotate(open_jobs=Count("jobs", filter=Q(jobs__closed_at__isnull=True)))
    filterset_fields = ("country", "registry_status", "is_blocked")
    search_fields = ("name", "domain")

    def perform_update(self, serializer):
        serializer.instance = services.update_employer(serializer.instance, **serializer.validated_data)


class StaffJobViewSet(_Moderation, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet):
    serializer_class = StaffJobSerializer
    queryset = _with_checks(Job.objects.select_related("employer"))
    filterset_fields = ("country", "trust_band", "visible", "hidden_by_moderator", "employer")
    search_fields = ("title", "employer__name")

    def _moderate(self, request, hidden: bool):
        body = ModerationNoteSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        job = services.set_job_hidden(self.get_object(), hidden, body.validated_data["note"])
        return Response(StaffJobSerializer(self.get_queryset().get(pk=job.pk)).data)

    @extend_schema(request=ModerationNoteSerializer, responses=StaffJobSerializer)
    @action(detail=True, methods=["post"])
    def hide(self, request, pk=None):
        return self._moderate(request, True)

    @extend_schema(request=ModerationNoteSerializer, responses=StaffJobSerializer)
    @action(detail=True, methods=["post"])
    def unhide(self, request, pk=None):
        return self._moderate(request, False)

    @extend_schema(request=None, responses={202: None})
    @action(detail=True, methods=["post"])
    def reverify(self, request, pk=None):
        job = self.get_object()
        with transaction.atomic():
            services.enqueue_verify(job.pk)
        return Response(status=status.HTTP_202_ACCEPTED)


# ---------------------------------------------------------------------------
# Offer checker and scam reports (M2-9, M2-10)
# ---------------------------------------------------------------------------


def _scam_error(exc: scams.ScamError) -> Response:
    return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)


class _ScopedPost(APIView):
    """Adds the view's scoped throttle to POSTs, on top of the default ones."""

    def get_throttles(self):
        throttles = super().get_throttles()
        return [*throttles, ScopedRateThrottle()] if self.request.method == "POST" else throttles


class OfferCheckListView(_ScopedPost, APIView):
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    throttle_scope = "offer_check"

    @extend_schema(responses=OfferCheckSerializer(many=True))
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response(OfferCheckSerializer(candidate.offer_checks.all()[:50], many=True).data)

    @extend_schema(request=OfferCheckCreateSerializer, responses={202: OfferCheckSerializer})
    @idempotent()
    def post(self, request):
        body = OfferCheckCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = candidate_services.get_or_create_candidate(request.user)
        try:
            check = scams.start_offer_check(
                candidate,
                text=body.validated_data.get("text", ""),
                upload=body.validated_data.get("file"),
                owner=request.user,
            )
        except scams.ScamError as exc:
            return _scam_error(exc)
        return Response(OfferCheckSerializer(check).data, status=status.HTTP_202_ACCEPTED)


def _own_check(request, check_id) -> OfferCheck:
    candidate = candidate_services.get_or_create_candidate(request.user)
    return get_object_or_404(OfferCheck, pk=check_id, candidate=candidate)


class OfferCheckDetailView(APIView):
    @extend_schema(responses=OfferCheckSerializer)
    def get(self, request, check_id):
        return Response(OfferCheckSerializer(_own_check(request, check_id)).data)

    @extend_schema(responses={204: None})
    def delete(self, request, check_id):
        scams.delete_offer_check(_own_check(request, check_id))
        return Response(status=status.HTTP_204_NO_CONTENT)


def _report_response(report, created) -> Response:
    return Response(
        MyReportSerializer(report).data, status=status.HTTP_201_CREATED if created else status.HTTP_200_OK
    )


class OfferCheckReportView(_ScopedPost, APIView):
    throttle_scope = "scam_report"

    @extend_schema(request=ReportSerializer, responses={201: MyReportSerializer})
    def post(self, request, check_id):
        body = ReportSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            report, created = scams.report_offer(
                request.user, _own_check(request, check_id), **body.validated_data
            )
        except scams.ScamError as exc:
            return _scam_error(exc)
        return _report_response(report, created)


class JobReportView(_ScopedPost, APIView):
    throttle_scope = "scam_report"

    @extend_schema(request=ReportSerializer, responses={201: MyReportSerializer})
    def post(self, request, job_id):
        body = ReportSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        job = get_object_or_404(Job, pk=job_id, hidden_by_moderator=False)
        report, created = scams.report_job(request.user, job, **body.validated_data)
        return _report_response(report, created)


class PublicScamListView(APIView):
    """Confirmed scams, public by design (principle A8). Nothing about reporters."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(responses=PublicScamSerializer(many=True))
    def get(self, request):
        return Response(PublicScamSerializer(scams.public_list(), many=True).data)


class StaffScamReportViewSet(
    _Moderation, mixins.ListModelMixin, mixins.RetrieveModelMixin, viewsets.GenericViewSet
):
    serializer_class = StaffScamReportSerializer
    queryset = ScamReport.objects.select_related("job", "reporter", "offer_check")
    filterset_fields = ("status", "job", "employer", "published")
    search_fields = ("company_name", "sender_domain")

    @extend_schema(request=ReviewSerializer, responses=StaffScamReportSerializer)
    @action(detail=True, methods=["post"])
    def review(self, request, pk=None):
        body = ReviewSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            report = scams.review(self.get_object(), request.user, **body.validated_data)
        except scams.ScamError as exc:
            return _scam_error(exc)
        return Response(StaffScamReportSerializer(self.get_queryset().get(pk=report.pk)).data)


class JobAlertSettingsView(APIView):
    """New matching jobs, at most one digest a day and never the same job twice
    (US-204). Which channels it uses is the `job_alert` notification preference."""

    @extend_schema(operation_id="ai_job_alerts_get", responses={200: JobAlertSettingsSerializer})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response(JobAlertSettingsSerializer(alerts.settings_for(candidate)).data)

    @extend_schema(
        operation_id="ai_job_alerts_update",
        request=JobAlertSettingsSerializer,
        responses={200: JobAlertSettingsSerializer},
    )
    def patch(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        serializer = JobAlertSettingsSerializer(
            alerts.settings_for(candidate), data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data)


class JobAlertHistoryView(APIView):
    @extend_schema(operation_id="ai_job_alerts_history", responses={200: JobAlertSentSerializer(many=True)})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        sent = JobAlertSent.objects.filter(candidate=candidate).select_related("job__employer")[:100]
        return Response(JobAlertSentSerializer(sent, many=True).data)
