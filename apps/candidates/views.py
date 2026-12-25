"""The candidate's own profile: ``/api/ai/v1/me/…``.

A candidate only ever sees their own records: every queryset starts from the
``Candidate`` resolved from ``request.user``, never from an id in the URL.
"""

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers, status
from rest_framework.parsers import BaseParser, FormParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, ScopedRateThrottle
from rest_framework.views import APIView

from apps.core.idempotency import idempotent

from . import dashboard, data_rights, public_profile, services, uploads, vault
from .models import DataExport, FundsCheck, OccupationCode, ProfileFact, UploadSession
from .serializers import (
    CandidateDocumentSerializer,
    CandidateDocumentUploadSerializer,
    CandidateOccupationSerializer,
    ChooseDestinationSerializer,
    ChooseOccupationSerializer,
    DestinationStatusSerializer,
    DocumentAccessSerializer,
    DocumentDetailsSerializer,
    ErasureSerializer,
    FactEditSerializer,
    FactIdsSerializer,
    FactVersionSerializer,
    FundsCheckRequestSerializer,
    FundsCheckSerializer,
    MeSerializer,
    NewFactSerializer,
    OccupationCodeSerializer,
    OccupationSuggestionSerializer,
    ProfileFactSerializer,
    QuestionnaireSerializer,
    UploadSessionCreateSerializer,
    UploadSessionSerializer,
)


class _RawParser(BaseParser):
    """Upload chunks arrive as raw bytes."""

    media_type = "application/octet-stream"

    def parse(self, stream, media_type=None, parser_context=None):
        return stream.read()


def _error(exc: services.ProfileError, http_status: int, **extra) -> Response:
    return Response({"detail": str(exc), "code": exc.code, **extra}, status=http_status)


def _candidate(request):
    return services.get_or_create_candidate(request.user)


class MeView(APIView):
    @extend_schema(responses=MeSerializer)
    def get(self, request):
        return Response(MeSerializer(_candidate(request)).data)


class OnboardingCompleteView(APIView):
    """The last onboarding step's "Build my plan". Completing twice is fine."""

    @extend_schema(request=None, responses=MeSerializer)
    def post(self, request):
        try:
            candidate = services.complete_onboarding(_candidate(request))
        except services.OnboardingIncomplete as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(MeSerializer(candidate).data)


class ConfirmedProfileView(APIView):
    """Exactly what the rules engine sees. Shown to the candidate on request:
    no hidden inputs."""

    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response(services.confirmed_profile(_candidate(request)))


# --- Documents ---------------------------------------------------------------


class DocumentListView(APIView):
    parser_classes = [MultiPartParser, FormParser]
    throttle_scope = "upload"

    def get_throttles(self):
        return (
            [*super().get_throttles(), ScopedRateThrottle()]
            if self.request.method == "POST"
            else super().get_throttles()
        )

    @extend_schema(responses=CandidateDocumentSerializer(many=True))
    def get(self, request):
        documents = _candidate(request).documents.all()
        return Response(CandidateDocumentSerializer(documents, many=True).data)

    @extend_schema(request=CandidateDocumentUploadSerializer, responses={202: CandidateDocumentSerializer})
    @idempotent()
    def post(self, request):
        body = CandidateDocumentUploadSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            added = services.add_document(
                _candidate(request),
                body.validated_data["file"],
                body.validated_data["kind"],
                owner=request.user,
            )
        except services.UploadRejected as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        data = CandidateDocumentSerializer(added.document).data
        return Response(
            {**data, "duplicate": not added.created},
            status=status.HTTP_202_ACCEPTED if added.created else status.HTTP_200_OK,
        )


class DocumentDetailView(APIView):
    @extend_schema(responses=CandidateDocumentSerializer)
    def get(self, request, document_id):
        document = get_object_or_404(_candidate(request).documents, pk=document_id)
        return Response(CandidateDocumentSerializer(document).data)

    @extend_schema(request=DocumentDetailsSerializer, responses=CandidateDocumentSerializer)
    def patch(self, request, document_id):
        candidate = _candidate(request)
        get_object_or_404(candidate.documents, pk=document_id)
        body = DocumentDetailsSerializer(data=request.data, partial=True)
        body.is_valid(raise_exception=True)
        try:
            document = services.update_document_details(candidate, document_id, **body.validated_data)
        except ValueError as exc:
            return Response({"detail": str(exc), "code": "invalid_dates"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(CandidateDocumentSerializer(document).data)

    @extend_schema(responses={204: None})
    def delete(self, request, document_id):
        candidate = _candidate(request)
        get_object_or_404(candidate.documents, pk=document_id)
        services.delete_document(candidate, document_id, actor=request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _client_ip(request) -> str | None:
    forwarded = request.META.get("HTTP_X_FORWARDED_FOR", "")
    return forwarded.split(",")[0].strip() if forwarded else request.META.get("REMOTE_ADDR")


def _attachment(content: bytes, content_type: str, filename: str) -> HttpResponse:
    response = HttpResponse(content, content_type=content_type)
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    response["Cache-Control"] = "private, no-store"
    return response


class DocumentDownloadView(APIView):
    """The decrypted file, to its owner only; every download is logged."""

    @extend_schema(responses={(200, "application/octet-stream"): bytes})
    def get(self, request, document_id):
        candidate = _candidate(request)
        document = get_object_or_404(candidate.documents, pk=document_id)
        content = services.read_document(candidate, document, actor=request.user, ip=_client_ip(request))
        safe_name = (
            "".join(c for c in document.original_filename if c.isalnum() or c in "._- ")[:100] or "document"
        )
        return _attachment(content, document.content_type, safe_name)


class ExpiringDocumentsView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        return Response({"warnings": services.expiry_warnings(_candidate(request))})


class DocumentAccessLogView(APIView):
    """Who opened what, and when (US-501)."""

    @extend_schema(responses=DocumentAccessSerializer(many=True))
    def get(self, request):
        entries = _candidate(request).document_accesses.all()[:200]
        return Response(DocumentAccessSerializer(entries, many=True).data)


# --- Resumable uploads -------------------------------------------------------


class UploadSessionListView(APIView):
    @extend_schema(request=UploadSessionCreateSerializer, responses={201: UploadSessionSerializer})
    def post(self, request):
        body = UploadSessionCreateSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            session = uploads.open_session(_candidate(request), **body.validated_data)
        except uploads.UploadError as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(UploadSessionSerializer(session).data, status=status.HTTP_201_CREATED)


class UploadSessionView(APIView):
    @extend_schema(responses=UploadSessionSerializer)
    def get(self, request, session_id):
        session = get_object_or_404(UploadSession, pk=session_id, candidate=_candidate(request))
        return Response(UploadSessionSerializer(session).data)


class UploadChunkView(APIView):
    """``PUT`` the raw bytes of chunk ``index`` (``application/octet-stream``)."""

    parser_classes = [_RawParser]
    throttle_scope = "upload"

    def get_throttles(self):
        return [*super().get_throttles(), ScopedRateThrottle()]

    @extend_schema(request={"application/octet-stream": bytes}, responses={200: dict})
    def put(self, request, session_id, index):
        try:
            got = uploads.put_chunk(_candidate(request), session_id, int(index), request.body)
        except UploadSession.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except uploads.UploadError as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response({"received": got})


class UploadCompleteView(APIView):
    @extend_schema(
        request=None, responses={201: CandidateDocumentSerializer, 200: CandidateDocumentSerializer}
    )
    def post(self, request, session_id):
        try:
            document, created = uploads.complete(_candidate(request), session_id, owner=request.user)
        except UploadSession.DoesNotExist:
            return Response(status=status.HTTP_404_NOT_FOUND)
        except (uploads.UploadError, services.UploadRejected) as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(
            CandidateDocumentSerializer(document).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


# --- The funds checker (M5-3) ------------------------------------------------


class FundsCheckListView(APIView):
    @extend_schema(responses=FundsCheckSerializer(many=True))
    def get(self, request):
        return Response(FundsCheckSerializer(_candidate(request).funds_checks.all()[:50], many=True).data)

    @extend_schema(request=FundsCheckRequestSerializer, responses={202: FundsCheckSerializer})
    @idempotent()
    def post(self, request):
        body = FundsCheckRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            check = services.start_funds_check(
                _candidate(request),
                body.validated_data["documents"],
                route_code=body.validated_data["route"] or None,
                owner=request.user,
            )
        except services.FundsError as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(FundsCheckSerializer(check).data, status=status.HTTP_202_ACCEPTED)


class FundsCheckDetailView(APIView):
    @extend_schema(responses=FundsCheckSerializer)
    def get(self, request, check_id):
        return Response(
            FundsCheckSerializer(
                get_object_or_404(FundsCheck, pk=check_id, candidate=_candidate(request))
            ).data
        )


# --- Facts -------------------------------------------------------------------


def _fact_response(call) -> Response:
    try:
        fact = call()
    except services.VersionConflict as exc:
        return _error(exc, status.HTTP_409_CONFLICT, current=ProfileFactSerializer(exc.fact).data)
    except ProfileFact.DoesNotExist:
        return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
    except ValueError as exc:
        return Response({"detail": str(exc), "code": "invalid_fact"}, status=status.HTTP_400_BAD_REQUEST)
    return Response(ProfileFactSerializer(fact).data)


class FactListView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("status", str, enum=ProfileFact.Status.values),
            OpenApiParameter("kind", str, enum=ProfileFact.Kind.values),
        ],
        responses=ProfileFactSerializer(many=True),
    )
    def get(self, request):
        facts = _candidate(request).facts.select_related("source_document")
        if state := request.query_params.get("status"):
            facts = facts.filter(status=state)
        if kind := request.query_params.get("kind"):
            facts = facts.filter(kind=kind)
        return Response(ProfileFactSerializer(facts, many=True).data)

    @extend_schema(request=NewFactSerializer, responses={201: ProfileFactSerializer})
    @idempotent()
    def post(self, request):
        body = NewFactSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            fact = services.add_fact(
                _candidate(request), body.validated_data["kind"], body.validated_data["data"]
            )
        except ValueError as exc:
            return Response({"detail": str(exc), "code": "invalid_fact"}, status=status.HTTP_400_BAD_REQUEST)
        return Response(ProfileFactSerializer(fact).data, status=status.HTTP_201_CREATED)


class FactDetailView(APIView):
    @extend_schema(request=FactEditSerializer, responses=ProfileFactSerializer)
    def patch(self, request, fact_id):
        body = FactEditSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = _candidate(request)
        return _fact_response(
            lambda: services.edit_fact(
                candidate, fact_id, body.validated_data["version"], body.validated_data["data"]
            )
        )


class FactConfirmView(APIView):
    @extend_schema(request=FactVersionSerializer, responses=ProfileFactSerializer)
    def post(self, request, fact_id):
        body = FactVersionSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = _candidate(request)
        return _fact_response(
            lambda: services.confirm_fact(candidate, fact_id, body.validated_data["version"])
        )


class FactRejectView(APIView):
    @extend_schema(request=FactVersionSerializer, responses=ProfileFactSerializer)
    def post(self, request, fact_id):
        body = FactVersionSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = _candidate(request)
        return _fact_response(
            lambda: services.reject_fact(candidate, fact_id, body.validated_data["version"])
        )


class FactsViewedView(APIView):
    @extend_schema(request=FactIdsSerializer, responses={200: dict})
    def post(self, request):
        body = FactIdsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return Response({"marked": services.mark_viewed(_candidate(request), body.validated_data["ids"])})


class FactsConfirmViewedView(APIView):
    @extend_schema(request=None, responses={200: dict})
    def post(self, request):
        try:
            count = services.confirm_all_viewed(_candidate(request))
        except services.NotAllViewed as exc:
            return _error(exc, status.HTTP_409_CONFLICT, fact_ids=[str(i) for i in exc.fact_ids])
        return Response({"confirmed": count})


# --- Questionnaire -------------------------------------------------------------


class QuestionnaireView(APIView):
    @extend_schema(responses=QuestionnaireSerializer)
    def get(self, request):
        return Response(QuestionnaireSerializer(services.get_questionnaire(_candidate(request))).data)

    @extend_schema(request=QuestionnaireSerializer, responses=QuestionnaireSerializer)
    def patch(self, request):
        candidate = _candidate(request)
        body = QuestionnaireSerializer(services.get_questionnaire(candidate), data=request.data, partial=True)
        body.is_valid(raise_exception=True)
        questionnaire = services.save_questionnaire(candidate, body.validated_data)
        return Response(QuestionnaireSerializer(questionnaire).data)


# --- Destination ----------------------------------------------------------------


class DestinationView(APIView):
    @extend_schema(responses=DestinationStatusSerializer)
    def get(self, request):
        return Response(DestinationStatusSerializer(services.destination_status(_candidate(request))).data)

    @extend_schema(request=ChooseDestinationSerializer, responses=DestinationStatusSerializer)
    @idempotent()
    def post(self, request):
        body = ChooseDestinationSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        candidate = _candidate(request)
        try:
            services.choose_destination(candidate, body.validated_data["country"])
        except services.SwitchTooSoon as exc:
            return _error(exc, status.HTTP_409_CONFLICT, next_switch_allowed_at=exc.allowed_at.isoformat())
        except services.UnsupportedDestination as exc:
            return _error(exc, status.HTTP_400_BAD_REQUEST)
        return Response(DestinationStatusSerializer(services.destination_status(candidate)).data)


# --- Occupation -------------------------------------------------------------------


class OccupationSearchView(APIView):
    @extend_schema(
        parameters=[
            OpenApiParameter("q", str, required=True),
            OpenApiParameter("system", str, enum=OccupationCode.System.values),
        ],
        responses=OccupationCodeSerializer(many=True),
    )
    def get(self, request):
        system = request.query_params.get("system") or OccupationCode.System.ISCO08
        results = services.search_occupations(request.query_params.get("q", ""), system)
        return Response(OccupationCodeSerializer(results, many=True).data)


class OccupationView(APIView):
    @extend_schema(responses=CandidateOccupationSerializer)
    def get(self, request):
        occupation = _candidate(request).occupations.filter(is_primary=True).first()
        if occupation is None:
            return Response(
                {"detail": "No occupation chosen yet.", "code": "not_set"}, status=status.HTTP_404_NOT_FOUND
            )
        return Response(CandidateOccupationSerializer(occupation).data)

    @extend_schema(request=ChooseOccupationSerializer, responses=CandidateOccupationSerializer)
    def post(self, request):
        body = ChooseOccupationSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            occupation = services.set_occupation(_candidate(request), **body.validated_data)
        except OccupationCode.DoesNotExist:
            return Response(
                {"detail": "Unknown occupation code.", "code": "unknown_code"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(CandidateOccupationSerializer(occupation).data, status=status.HTTP_201_CREATED)


class OccupationSuggestionsView(APIView):
    @extend_schema(responses=OccupationSuggestionSerializer(many=True))
    def get(self, request):
        return Response(
            OccupationSuggestionSerializer(services.suggest_occupations(_candidate(request)), many=True).data
        )


# --- Data rights (D5) --------------------------------------------------------


class DataExportListView(APIView):
    @extend_schema(responses={200: dict})
    def get(self, request):
        exports = _candidate(request).exports.all()[:10]
        return Response(
            [
                {
                    "id": str(e.pk),
                    "status": e.status,
                    "size_bytes": e.size_bytes,
                    "expires_at": e.expires_at,
                    "created_at": e.created_at,
                }
                for e in exports
            ]
        )

    @extend_schema(request=None, responses={202: dict})
    @idempotent()
    def post(self, request):
        export = data_rights.request_export(_candidate(request), owner=request.user)
        return Response(
            {"id": str(export.pk), "status": export.status, "task_id": export.task_id},
            status=status.HTTP_202_ACCEPTED,
        )


class DataExportDownloadView(APIView):
    @extend_schema(responses={(200, "application/zip"): bytes})
    def get(self, request, export_id):
        candidate = _candidate(request)
        export = get_object_or_404(
            DataExport, pk=export_id, candidate=candidate, status=DataExport.Status.READY
        )
        return _attachment(
            vault.read(export.file, candidate),
            "application/zip",
            f"nasuru-ai-data-{export.created_at:%Y%m%d}.zip",
        )


class ErasureView(APIView):
    """Erase every Nasuru AI record and file. The data key is shredded at once."""

    @extend_schema(request=ErasureSerializer, responses={202: dict})
    def post(self, request):
        body = ErasureSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            record = data_rights.request_erasure(request.user, password=body.validated_data["password"])
        except data_rights.DataRightsError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "erasure_id": record.pk,
                "key_shredded_at": record.key_shredded_at,
                "detail": "Your files are now unreadable. Everything is deleted within minutes.",
            },
            status=status.HTTP_202_ACCEPTED,
        )


# --- Shareable profile ------------------------------------------------------------------------


class PublicProfileSettingsSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(required=False)
    headline = serializers.CharField(max_length=140, required=False, allow_blank=True)
    about = serializers.CharField(max_length=1200, required=False, allow_blank=True)
    show_email = serializers.BooleanField(required=False)
    show_phone = serializers.BooleanField(required=False)
    sections = serializers.ListField(
        child=serializers.ChoiceField(choices=public_profile.SECTIONS), required=False
    )


class PublicProfileStateSerializer(serializers.Serializer):
    enabled = serializers.BooleanField()
    slug = serializers.CharField()
    url = serializers.CharField()
    headline = serializers.CharField(allow_blank=True)
    suggested_headline = serializers.CharField(allow_blank=True)
    about = serializers.CharField(allow_blank=True)
    show_email = serializers.BooleanField()
    show_phone = serializers.BooleanField()
    has_verified_phone = serializers.BooleanField()
    sections = serializers.ListField(child=serializers.CharField())
    view_count = serializers.IntegerField()
    last_viewed_at = serializers.DateTimeField(allow_null=True)


class PublicProfileSerializer(serializers.Serializer):
    name = serializers.CharField()
    first_name = serializers.CharField(allow_blank=True)
    headline = serializers.CharField(allow_blank=True)
    about = serializers.CharField(allow_blank=True)
    email = serializers.CharField(allow_blank=True)
    phone = serializers.CharField(allow_blank=True)
    sections = serializers.DictField(child=serializers.ListField(child=serializers.DictField()))
    updated_at = serializers.DateTimeField()


class PublicProfileSettingsView(APIView):
    """The candidate's shareable profile: on or off, what it shows, its link."""

    @extend_schema(responses=PublicProfileStateSerializer)
    def get(self, request):
        profile = public_profile.get_or_create(_candidate(request))
        return Response(public_profile.settings_view(profile))

    @extend_schema(request=PublicProfileSettingsSerializer, responses=PublicProfileStateSerializer)
    def patch(self, request):
        body = PublicProfileSettingsSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        profile = public_profile.update(
            public_profile.get_or_create(_candidate(request)), body.validated_data
        )
        return Response(public_profile.settings_view(profile))


class PublicProfileNewLinkView(APIView):
    """Replace the link, so copies of the old one stop working."""

    @extend_schema(request=None, responses=PublicProfileStateSerializer)
    def post(self, request):
        profile = public_profile.new_link(public_profile.get_or_create(_candidate(request)))
        return Response(public_profile.settings_view(profile))


class PublicProfileView(APIView):
    """Public, no login: the profile page anyone with the link sees."""

    permission_classes = [AllowAny]
    authentication_classes: list = []
    throttle_classes = [AnonRateThrottle]

    @extend_schema(responses=PublicProfileSerializer)
    def get(self, request, slug):
        view = public_profile.public_view(slug)
        if view is None:
            return Response(
                {"detail": "This profile isn't shared, or the link has changed.", "code": "not_found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(view)


# --- Dashboard ---------------------------------------------------------------


class DashboardStep(serializers.Serializer):
    code = serializers.CharField()
    name = serializers.CharField()


class DashboardPlan(serializers.Serializer):
    country = serializers.CharField()
    steps = DashboardStep(many=True)
    chosen_at = serializers.DateTimeField(allow_null=True)


class DashboardTodo(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()


class DashboardTodos(serializers.Serializer):
    open = serializers.IntegerField()
    done = serializers.IntegerField()
    total = serializers.IntegerField()
    next = DashboardTodo(many=True)


class DashboardQuest(serializers.Serializer):
    title = serializers.CharField()
    href = serializers.CharField()


class DashboardJourney(serializers.Serializer):
    xp = serializers.IntegerField()
    level = serializers.IntegerField()
    level_name = serializers.CharField()
    next_level_xp = serializers.IntegerField(allow_null=True)
    badges = serializers.IntegerField()
    quests_done = serializers.IntegerField()
    quests_total = serializers.IntegerField()
    next_quest = DashboardQuest(allow_null=True)


class DashboardStateCount(serializers.Serializer):
    state = serializers.CharField()
    count = serializers.IntegerField()


class DashboardCard(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField()
    title = serializers.CharField()
    organisation = serializers.CharField()
    state = serializers.CharField()
    state_label = serializers.CharField()
    updated_at = serializers.DateTimeField()


class DashboardTracker(serializers.Serializer):
    active = serializers.IntegerField()
    applied = serializers.IntegerField()
    interviews = serializers.IntegerField()
    offers = serializers.IntegerField()
    by_state = DashboardStateCount(many=True)
    recent = DashboardCard(many=True)


class DashboardStudy(serializers.Serializer):
    active = serializers.IntegerField()
    submitted = serializers.IntegerField()
    offers = serializers.IntegerField()


class DashboardDeadline(serializers.Serializer):
    id = serializers.UUIDField()
    title = serializers.CharField()
    organisation = serializers.CharField()
    date = serializers.DateField()
    days_left = serializers.IntegerField()


class DashboardDeadlines(serializers.Serializer):
    upcoming = serializers.IntegerField()
    next = DashboardDeadline(many=True)


class DashboardExpiring(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    expires_on = serializers.DateField()
    expired = serializers.BooleanField()


class DashboardDocuments(serializers.Serializer):
    uploaded = serializers.IntegerField()
    expiring = DashboardExpiring(many=True)
    cvs = serializers.IntegerField()
    cover_letters = serializers.IntegerField()
    statements = serializers.IntegerField()


class DashboardJobs(serializers.Serializer):
    saved = serializers.IntegerField()
    alerts_on = serializers.BooleanField()
    answer_packs = serializers.IntegerField()


class DashboardPractice(serializers.Serializer):
    sessions = serializers.IntegerField()
    completed = serializers.IntegerField()
    last_at = serializers.DateTimeField(allow_null=True)


class DashboardProfile(serializers.Serializer):
    confirmed = serializers.IntegerField()
    to_check = serializers.IntegerField()
    shared = serializers.BooleanField()
    views = serializers.IntegerField()


class DashboardSubscription(serializers.Serializer):
    plan = serializers.CharField()
    paid = serializers.BooleanField()
    ends_at = serializers.DateTimeField(allow_null=True)


class DashboardActivity(serializers.Serializer):
    kind = serializers.CharField()
    text = serializers.CharField()
    at = serializers.DateTimeField()
    href = serializers.CharField()


class DashboardSerializer(serializers.Serializer):
    """Each section is null when it couldn't be read; the rest still arrive."""

    first_name = serializers.CharField()
    plan = DashboardPlan(allow_null=True)
    todos = DashboardTodos(allow_null=True)
    journey = DashboardJourney(allow_null=True)
    tracker = DashboardTracker(allow_null=True)
    study = DashboardStudy(allow_null=True)
    deadlines = DashboardDeadlines(allow_null=True)
    documents = DashboardDocuments(allow_null=True)
    jobs = DashboardJobs(allow_null=True)
    practice = DashboardPractice(allow_null=True)
    profile = DashboardProfile(allow_null=True)
    subscription = DashboardSubscription(allow_null=True)
    activity = DashboardActivity(many=True, allow_null=True)


class DashboardView(APIView):
    """Everything the candidate is doing, in summary, in one read."""

    @extend_schema(operation_id="ai_dashboard", responses=DashboardSerializer)
    def get(self, request):
        candidate = services.get_or_create_candidate(request.user)
        return Response(DashboardSerializer(dashboard.summary(candidate)).data)
