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
from apps.candidates.serializers import CandidateDocumentSerializer
from apps.core.idempotency import idempotent

from . import alerts, filters, fit, guide, scams, services
from .models import (
    Employer,
    Job,
    JobAlertSent,
    JobApplyClick,
    JobCheck,
    JobSearch,
    OfferCheck,
    SavedJob,
    ScamReport,
)
from .normalize import normalize_title
from .serializers import (
    ApplyClickSerializer,
    EmployerSerializer,
    JobAlertSentSerializer,
    JobAlertSettingsSerializer,
    JobDetailSerializer,
    JobFiltersSerializer,
    JobOfferGuideSerializer,
    JobSearchSerializer,
    JobSerializer,
    ModerationNoteSerializer,
    MyReportSerializer,
    OfferCheckCreateSerializer,
    OfferCheckSerializer,
    OfferSaveSerializer,
    PublicOfferCheckCreateSerializer,
    PublicOfferCheckSerializer,
    PublicScamSerializer,
    ReportSerializer,
    ReviewSerializer,
    StaffJobSerializer,
    StaffScamReportSerializer,
)

#: Fit is computed in Python, so a search scores at most this many jobs (the
#: most trusted, most recent first) before ranking.
MAX_SCORED = 500
#: "Similar jobs" on a job's page: this many, from the closest titles.
SIMILAR = 6


def _with_checks(jobs):
    return jobs.prefetch_related(Prefetch("checks", queryset=JobCheck.objects.order_by("kind")))


def _fitted(job: Job, result: fit.Fit, saved: set, *, detail: bool = False) -> dict:
    data = (JobDetailSerializer if detail else JobSerializer)(job).data
    data["fit"] = {
        "score": result.score,
        "reasons": result.reasons,
        "factors": result.factors,
        "hard_filters": result.hard_filters,
    }
    data["saved"] = job.pk in saved
    return data


def _saved(candidate, jobs) -> set:
    return set(SavedJob.objects.filter(candidate=candidate, job__in=jobs).values_list("job_id", flat=True))


def _query_filters(params) -> dict:
    """The list's query string as JobFiltersSerializer input. Places come as
    ``city`` (repeat it for several)."""
    data: dict = {"cities": params.getlist("city")}
    for name in ("q", "remote", "route", "meets_salary_threshold", "language", "posted_within", "sponsor"):
        if params.get(name) not in (None, ""):
            data[name] = params.get(name)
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
            OpenApiParameter(
                "city", str, many=True, description="A place in the job's location; repeat for several."
            ),
            OpenApiParameter(
                "route", str, description="A route code: its country, and its salary rule where checked."
            ),
            OpenApiParameter("meets_salary_threshold", bool),
            OpenApiParameter("language", str, enum=list(filters.LANGUAGES)),
            OpenApiParameter("posted_within", int, description=f"Days, 1–{filters.MAX_POSTED_WITHIN}."),
            OpenApiParameter("sponsor", str, enum=list(filters.SPONSOR_EVIDENCE)),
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
        body = JobFiltersSerializer(data=_query_filters(params))
        body.is_valid(raise_exception=True)
        wanted = filters.Filters(**body.validated_data)
        include_caution = params.get("include_caution") in ("1", "true")
        jobs = filters.filter_queryset(
            services.listing_queryset(country, include_caution=include_caution), wanted
        )
        if wanted.q:
            words = normalize_title(wanted.q)
            jobs = jobs.annotate(similarity=TrigramSimilarity("normalized_title", words)).filter(
                Q(normalized_title__icontains=words) | Q(similarity__gte=0.3)
            )

        candidates = _with_checks(jobs).order_by("-trust_score", "-posted_at")[:MAX_SCORED]
        profile = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
        scored, excluded = [], {"german": 0}
        for job in candidates:
            if not filters.keep(job, wanted):
                excluded["german"] += 1  # the English-only filter
                continue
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
        saved = _saved(candidate, [job for job, _ in window])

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
        data = _fitted(job, result, _saved(candidate, [job]), detail=True)
        data["fit"]["excluded"] = result.excluded
        data["last_apply_click"] = (
            JobApplyClick.objects.filter(candidate=candidate, job=job)
            .order_by("-created_at")
            .values_list("created_at", flat=True)
            .first()
        )
        return Response(data)


class SimilarJobsView(APIView):
    """Verified jobs with close titles in the same country, best fit first."""

    @extend_schema(responses={200: dict})
    def get(self, request, job_id):
        candidate = candidate_services.get_or_create_candidate(request.user)
        job = _candidate_job(job_id)
        close = (
            services.listing_queryset(job.country)
            .exclude(pk=job.pk)
            .annotate(similarity=TrigramSimilarity("normalized_title", job.normalized_title))
            .filter(similarity__gte=0.3)
            .order_by("-similarity", "-trust_score")[: SIMILAR * 5]
        )
        profile = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
        scored = [(other, fit.compute(other, profile)) for other in _with_checks(close)]
        scored = [pair for pair in scored if not pair[1].excluded]
        scored.sort(key=lambda pair: (pair[1].score, pair[0].trust_score or 0), reverse=True)
        window = scored[:SIMILAR]
        saved = _saved(candidate, [other for other, _ in window])
        return Response({"results": [_fitted(other, result, saved) for other, result in window]})


class ApplyClickView(APIView):
    """Record "Apply on the employer's site" before the browser opens it."""

    @extend_schema(request=None, responses={201: ApplyClickSerializer})
    def post(self, request, job_id):
        candidate = candidate_services.get_or_create_candidate(request.user)
        job = _candidate_job(job_id)
        click = JobApplyClick.objects.create(candidate=candidate, job=job)
        return Response(
            ApplyClickSerializer({"apply_url": job.apply_url, "clicked_at": click.created_at}).data,
            status=status.HTTP_201_CREATED,
        )


class JobSearchListView(APIView):
    """Saved searches (web.md §7.1). Alerts follow the ones with alerts on."""

    @extend_schema(responses={200: JobSearchSerializer(many=True)})
    def get(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        return Response(JobSearchSerializer(candidate.job_searches.all(), many=True).data)

    @extend_schema(request=JobSearchSerializer, responses={201: JobSearchSerializer})
    def post(self, request):
        candidate = candidate_services.get_or_create_candidate(request.user)
        body = JobSearchSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if candidate.job_searches.count() >= JobSearch.MAX_PER_CANDIDATE:
            return Response(
                {
                    "detail": f"You can keep {JobSearch.MAX_PER_CANDIDATE} saved searches. Delete one first.",
                    "code": "too_many_searches",
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        body.save(candidate=candidate)
        return Response(body.data, status=status.HTTP_201_CREATED)


class JobSearchDetailView(APIView):
    def _search(self, request, search_id) -> JobSearch:
        candidate = candidate_services.get_or_create_candidate(request.user)
        return get_object_or_404(JobSearch, pk=search_id, candidate=candidate)

    @extend_schema(request=JobSearchSerializer, responses={200: JobSearchSerializer})
    def patch(self, request, search_id):
        body = JobSearchSerializer(self._search(request, search_id), data=request.data, partial=True)
        body.is_valid(raise_exception=True)
        body.save()
        return Response(body.data)

    @extend_schema(responses={204: None})
    def delete(self, request, search_id):
        self._search(request, search_id).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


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


class PublicOfferCheckView(_ScopedPost, APIView):
    """The free, no-account offer checker (web.md §3, §7.3): paste an offer and
    get the same scam verdict a candidate gets. Anonymous and text-only, held
    down by the ``public_offer_check`` scope (on top of the global anonymous
    floor) so the paid model step can't be run up by a stranger. The unguessable
    check id is the only handle on the result, read back through
    ``PublicOfferCheckDetailView``."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_scope = "public_offer_check"

    @extend_schema(request=PublicOfferCheckCreateSerializer, responses={202: PublicOfferCheckSerializer})
    def post(self, request):
        body = PublicOfferCheckCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            check = scams.start_public_offer_check(text=body.validated_data["text"])
        except scams.ScamError as exc:
            return _scam_error(exc)
        return Response(PublicOfferCheckSerializer(check).data, status=status.HTTP_202_ACCEPTED)


class PublicOfferCheckDetailView(APIView):
    """Poll an anonymous check by its id. Scoped to anonymous checks only, so a
    guessed id can never surface a signed-in candidate's check."""

    permission_classes = [AllowAny]
    authentication_classes: list = []

    @extend_schema(responses=PublicOfferCheckSerializer)
    def get(self, request, check_id):
        check = get_object_or_404(OfferCheck, pk=check_id, candidate__isnull=True)
        return Response(PublicOfferCheckSerializer(check).data)


class OfferSaveView(APIView):
    """Keep a checked offer in the candidate's documents, as an offer letter."""

    @extend_schema(request=OfferSaveSerializer, responses={201: CandidateDocumentSerializer})
    def post(self, request, check_id):
        body = OfferSaveSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            added = scams.save_offer_to_documents(
                _own_check(request, check_id), owner=request.user, **body.validated_data
            )
        except scams.ScamError as exc:
            return _scam_error(exc)
        return Response(
            CandidateDocumentSerializer(added.document).data,
            status=status.HTTP_201_CREATED if added.created else status.HTTP_200_OK,
        )


class JobOfferGuideView(APIView):
    """What a real offer and sponsorship process looks like, from official
    sources. Public: it's the same for everyone."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @extend_schema(
        parameters=[OpenApiParameter("country", str, required=True, enum=sorted(DESTINATIONS))],
        responses={200: JobOfferGuideSerializer},
    )
    def get(self, request):
        country = (request.query_params.get("country") or "").upper()
        if country not in DESTINATIONS:
            return Response(
                {"detail": "Pass ?country= with a destination we cover.", "code": "unknown_country"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(JobOfferGuideSerializer(guide.job_offer(country)).data)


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
