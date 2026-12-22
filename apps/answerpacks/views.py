"""The answer pack screen (US-301, US-305): request a pack for a job, read it,
copy and edit answers; and CVs and cover letters (US-303). A candidate only
ever sees their own."""

from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.billing import services as billing
from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.candidates.models import DESTINATIONS
from apps.core.idempotency import idempotent
from apps.jobs import services as job_services
from apps.schools.models import Programme
from apps.tracking import services as tracking

from . import documents, extension, page, services
from .models import Answer, AnswerPack, GeneratedDocument, PageAnswers
from .serializers import (
    AnswerEditSerializer,
    AnswerPackSerializer,
    AnswerPackSummarySerializer,
    AnswerSerializer,
    BulletOrderSerializer,
    DocumentFormatSerializer,
    DocumentTextEditSerializer,
    ExtensionTokenSerializer,
    GeneratedDocumentRequestSerializer,
    GeneratedDocumentSerializer,
    LinkNotUsableSerializer,
    MatchRequestSerializer,
    PackFromUrlSerializer,
    PageAnswersSerializer,
    PageCheckRequestSerializer,
    PageWriteRequestSerializer,
    PairRequestSerializer,
    SectionOrderSerializer,
    TrackRequestSerializer,
)


def _candidate(request):
    return candidate_services.get_or_create_candidate(request.user)


class RequestPackView(APIView):
    """Prepare answers for a job. Asking again returns the same pack until the
    profile changes."""

    @extend_schema(request=None, responses={202: AnswerPackSerializer, 200: AnswerPackSerializer})
    @idempotent()
    def post(self, request, job_id):
        job = get_object_or_404(job_services.listing_queryset(include_caution=True), pk=job_id)
        try:
            pack, created = services.request_pack(_candidate(request), job, owner=request.user)
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        return Response(
            AnswerPackSerializer(pack).data,
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


class PackFromUrlView(APIView):
    """A pack from a pasted job link (web.md §8.2): the job's pack when it's a
    job we list; otherwise why not, and what to do instead."""

    @extend_schema(
        request=PackFromUrlSerializer,
        responses={
            202: AnswerPackSerializer,
            200: AnswerPackSerializer,
            400: LinkNotUsableSerializer,
            402: dict,
        },
    )
    @idempotent()
    def post(self, request):
        body = PackFromUrlSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            pack, created = services.pack_for_url(
                _candidate(request), body.validated_data["url"], owner=request.user
            )
        except services.LinkNotUsable as exc:
            return Response(
                {"detail": str(exc), "code": exc.code, "system": exc.system},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        return Response(
            AnswerPackSerializer(pack).data,
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


class PackListView(APIView):
    @extend_schema(responses=AnswerPackSummarySerializer(many=True))
    def get(self, request):
        packs = AnswerPack.objects.filter(candidate=_candidate(request)).select_related("job__employer")[:100]
        return Response(AnswerPackSummarySerializer(packs, many=True).data)


class PackDetailView(APIView):
    @extend_schema(responses=AnswerPackSerializer)
    def get(self, request, pack_id):
        pack = get_object_or_404(
            AnswerPack.objects.select_related("job__employer", "form_schema"),
            pk=pack_id,
            candidate=_candidate(request),
        )
        return Response(AnswerPackSerializer(pack).data)


class AnswerView(APIView):
    @extend_schema(request=AnswerEditSerializer, responses=AnswerSerializer)
    def patch(self, request, pack_id, answer_id):
        body = AnswerEditSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            answer = services.edit_answer(
                _candidate(request), pack_id, answer_id, body.validated_data["value"]
            )
        except Answer.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(AnswerSerializer(answer).data)


class RegenerateView(APIView):
    """Write a written answer again; the text it replaces is kept to compare."""

    @extend_schema(request=None, responses={202: AnswerSerializer})
    def post(self, request, pack_id, answer_id):
        try:
            answer = services.regenerate(_candidate(request), pack_id, answer_id, owner=request.user)
        except Answer.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        answer = Answer.objects.select_related("field").get(pk=answer.pk)
        return Response(AnswerSerializer(answer).data, status=status.HTTP_202_ACCEPTED)


class GeneratedDocumentListView(APIView):
    @extend_schema(responses=GeneratedDocumentSerializer(many=True))
    def get(self, request):
        docs = GeneratedDocument.objects.filter(candidate=_candidate(request)).select_related(
            "job", "programme__school"
        )[:100]
        return Response(GeneratedDocumentSerializer(docs, many=True).data)

    @extend_schema(request=GeneratedDocumentRequestSerializer, responses={202: GeneratedDocumentSerializer})
    @idempotent()
    def post(self, request):
        body = GeneratedDocumentRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        job = None
        if data["job"]:
            job = get_object_or_404(job_services.listing_queryset(include_caution=True), pk=data["job"])
        programme = None
        if data["programme"]:
            programme = get_object_or_404(
                Programme.objects.select_related("school__country").filter(is_active=True),
                pk=data["programme"],
            )
        try:
            document, created = services.request_document(
                _candidate(request),
                kind=data["kind"],
                job=job,
                programme=programme,
                country=data["country"],
                include_personal_details=data["include_personal_details"],
                in_local_language=data["in_local_language"],
                owner=request.user,
            )
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        except services.PackError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            GeneratedDocumentSerializer(document).data,
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


class GeneratedDocumentDetailView(APIView):
    def _get(self, request, document_id):
        return get_object_or_404(
            GeneratedDocument.objects.select_related("job", "programme__school"),
            pk=document_id,
            candidate=_candidate(request),
        )

    @extend_schema(responses=GeneratedDocumentSerializer)
    def get(self, request, document_id):
        return Response(GeneratedDocumentSerializer(self._get(request, document_id)).data)

    @extend_schema(responses={204: None})
    def delete(self, request, document_id):
        services.delete_document(self._get(request, document_id))
        return Response(status=status.HTTP_204_NO_CONTENT)


class GeneratedDocumentDownloadView(APIView):
    """The PDF or DOCX, decrypted for its owner (files are encrypted in storage).

    The query parameter is ``as``, not ``format``: DRF reserves ``?format=``
    to pick the *response's* renderer, and since neither "pdf" nor "docx" has
    one, ``?format=pdf`` would 404 before this view ever ran."""

    @extend_schema(
        parameters=[OpenApiParameter("as", str, enum=["pdf", "docx"])],
        responses={(200, "application/octet-stream"): bytes},
    )
    def get(self, request, document_id):
        candidate = _candidate(request)
        document = get_object_or_404(
            GeneratedDocument.objects.select_related("job__employer", "programme__school"),
            pk=document_id,
            candidate=candidate,
            status=GeneratedDocument.Status.READY,
        )
        kind = request.query_params.get("as", "pdf")
        if kind not in ("pdf", "docx"):
            return Response(
                {"detail": "Ask for pdf or docx.", "code": "bad_format"}, status=status.HTTP_400_BAD_REQUEST
            )
        content = vault.read(getattr(document, kind), candidate)
        content_type = (
            "application/pdf"
            if kind == "pdf"
            else ("application/vnd.openxmlformats-officedocument.wordprocessingml.document")
        )

        def slug(text: str) -> str:
            return "".join(c for c in text if c.isalnum() or c in " -").strip().replace(" ", "-")

        # web.md §9: "Firstname-Lastname-CV-Zalando.pdf" — the employer when
        # the document is for one job, else the country whose format it's in.
        name = slug(candidate.user.get_full_name()) or "Nasuru"
        if document.job is not None:
            target = slug(document.job.employer.name)
        elif document.programme is not None:
            target = slug(document.programme.school.name)
        else:
            target = document.country
        filename = f"{name}-{document.get_kind_display().replace(' ', '-')}-{target}.{kind}"
        response = HttpResponse(content, content_type=content_type)
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Cache-Control"] = "private, no-store"
        return response


class DocumentFormatsView(APIView):
    """Every destination's CV or résumé format, for the country chips and the
    rules panel ("Germany: photo optional (off)…")."""

    @extend_schema(responses=DocumentFormatSerializer(many=True))
    def get(self, request):
        data = [
            {
                "country": country,
                "country_name": name,
                "code": (fmt := documents.format_for(country)).code,
                "title": fmt.title,
                "pages": fmt.pages,
                "paper": fmt.paper,
                "language": fmt.language,
                "rules": fmt.rules,
            }
            for country, name in DESTINATIONS.items()
        ]
        return Response(DocumentFormatSerializer(data, many=True).data)


def _document_error(exc: services.PackError) -> Response:
    return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)


class DocumentTextView(APIView):
    """The CV's profile summary, or a cover letter's body — edited in place."""

    @extend_schema(request=DocumentTextEditSerializer, responses={200: GeneratedDocumentSerializer})
    def patch(self, request, document_id):
        body = DocumentTextEditSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            document = services.edit_document_text(
                _candidate(request), document_id, body.validated_data["value"]
            )
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data)


class DocumentSectionsView(APIView):
    """Drag-reorder the CV's sections (profile, experience, education…)."""

    @extend_schema(request=SectionOrderSerializer, responses={200: GeneratedDocumentSerializer})
    def patch(self, request, document_id):
        body = SectionOrderSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            document = services.reorder_sections(
                _candidate(request), document_id, body.validated_data["order"]
            )
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data)


class DocumentRoleBulletsView(APIView):
    """Drag-reorder one role's bullets."""

    @extend_schema(request=BulletOrderSerializer, responses={200: GeneratedDocumentSerializer})
    def patch(self, request, document_id, role_index):
        body = BulletOrderSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            document = services.reorder_bullets(
                _candidate(request), document_id, role_index, body.validated_data["order"]
            )
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data)


class DocumentBulletToggleView(APIView):
    """Include or exclude one bullet from the export."""

    @extend_schema(request=None, responses={200: GeneratedDocumentSerializer})
    def post(self, request, document_id, bullet_id):
        try:
            document = services.toggle_bullet(_candidate(request), document_id, bullet_id)
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.BulletNotFound:
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data)


class DocumentBulletTightenView(APIView):
    """AI "tighten this bullet" (web.md §9): a diff-able rewrite, capped per bullet."""

    @extend_schema(request=None, responses={202: GeneratedDocumentSerializer})
    def post(self, request, document_id, bullet_id):
        try:
            document = services.start_tighten(_candidate(request), document_id, bullet_id, owner=request.user)
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.BulletNotFound:
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data, status=status.HTTP_202_ACCEPTED)


class DocumentBulletRestoreView(APIView):
    """Back to what a tightened bullet said before."""

    @extend_schema(request=None, responses={200: GeneratedDocumentSerializer})
    def post(self, request, document_id, bullet_id):
        try:
            document = services.restore_bullet(_candidate(request), document_id, bullet_id)
        except GeneratedDocument.DoesNotExist:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        except services.BulletNotFound:
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        except services.PackError as exc:
            return _document_error(exc)
        return Response(GeneratedDocumentSerializer(document).data)


# ---------------------------------------------------------------------------
# The browser extension (M3-9)
# ---------------------------------------------------------------------------


class PairingCodeView(APIView):
    """Settings → Extension: a 6-digit code for pairing (signed-in web or app)."""

    throttle_scope = "extension_pair"

    def get_throttles(self):
        return [*super().get_throttles(), ScopedRateThrottle()]

    @extend_schema(request=None, responses={201: dict})
    def post(self, request):
        code = extension.new_pairing_code(request.user)
        return Response(
            {"code": code, "expires_in_seconds": int(extension.CODE_LIFETIME.total_seconds())},
            status=status.HTTP_201_CREATED,
        )


class ExtensionTokenListView(APIView):
    @extend_schema(responses=ExtensionTokenSerializer(many=True))
    def get(self, request):
        return Response(ExtensionTokenSerializer(request.user.extension_tokens.all()[:20], many=True).data)


class ExtensionTokenView(APIView):
    @extend_schema(responses={204: None})
    def delete(self, request, token_id):
        extension.revoke(request.user, token_id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class ExtensionPairView(APIView):
    """The extension exchanges a code for its scoped token. No session needed."""

    permission_classes = [AllowAny]
    authentication_classes = []
    throttle_scope = "extension_pair"

    def get_throttles(self):
        return [*super().get_throttles(), ScopedRateThrottle()]

    @extend_schema(request=PairRequestSerializer, responses={201: dict})
    def post(self, request):
        body = PairRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            token, raw = extension.pair(body.validated_data["code"], body.validated_data["device_label"])
        except extension.PairingFailed as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "token": raw,
                "scheme": extension.KEYWORD,
                "scopes": token.scopes,
                "expires_at": token.expires_at,
                "user": {"email": token.user.email, "name": token.user.get_full_name()},
            },
            status=status.HTTP_201_CREATED,
        )


class _ExtensionOnly(APIView):
    """Accepts only an extension token, and only with the view's scope."""

    authentication_classes = [extension.ExtensionTokenAuthentication]
    permission_classes = [extension.HasScope]


class ExtensionMeView(_ExtensionOnly, APIView):
    required_scope = "answerpacks:read"

    @extend_schema(responses={200: dict})
    def get(self, request):
        candidate = _candidate(request)
        entitlements = billing.entitlements(candidate)
        return Response(
            {
                "user": {"email": request.user.email, "name": request.user.get_full_name()},
                "plan": entitlements["plan"],
                "answer_packs": entitlements["meters"]["answer_pack"],
                "scopes": request.auth.scopes,
            }
        )


class ExtensionPacksView(_ExtensionOnly, APIView):
    required_scope = "answerpacks:read"

    @extend_schema(responses=AnswerPackSummarySerializer(many=True))
    def get(self, request):
        packs = AnswerPack.objects.filter(candidate=_candidate(request)).select_related("job__employer")[:20]
        return Response(AnswerPackSummarySerializer(packs, many=True).data)


class ExtensionPackView(_ExtensionOnly, APIView):
    required_scope = "answerpacks:read"

    @extend_schema(responses=AnswerPackSerializer)
    def get(self, request, pack_id):
        pack = get_object_or_404(
            AnswerPack.objects.select_related("job__employer", "form_schema"),
            pk=pack_id,
            candidate=_candidate(request),
        )
        return Response(AnswerPackSerializer(pack).data)


class ExtensionMatchView(_ExtensionOnly, APIView):
    """The fields on the page → an answer for each (US-304: under 5 s, no model call)."""

    required_scope = "forms:extract"

    @extend_schema(request=MatchRequestSerializer, responses={200: dict})
    def post(self, request):
        body = MatchRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return Response(
            extension.match(
                request.user, url=body.validated_data["url"], fields=body.validated_data["fields"]
            )
        )


class ExtensionCheckPageView(_ExtensionOnly, APIView):
    """Scam signs in the page's own words, and whether it's a job we've checked."""

    required_scope = "forms:extract"

    @extend_schema(request=PageCheckRequestSerializer, responses={200: dict})
    def post(self, request):
        body = PageCheckRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        return Response(page.check_page(body.validated_data["url"], body.validated_data["text"]))


class ExtensionWriteView(_ExtensionOnly, APIView):
    """Written answers for a page on a site we don't list. One answer pack per page."""

    required_scope = "forms:extract"

    @extend_schema(
        request=PageWriteRequestSerializer, responses={200: PageAnswersSerializer, 202: PageAnswersSerializer}
    )
    def post(self, request):
        body = PageWriteRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        try:
            row, created = page.request(
                _candidate(request),
                url=data["url"],
                title=data["title"],
                job_text=data["job_text"],
                questions=data["questions"],
                owner=request.user,
            )
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        return Response(
            {**PageAnswersSerializer(row).data, "notice": page.UNCHECKED_NOTICE},
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


class ExtensionWriteStatusView(_ExtensionOnly, APIView):
    required_scope = "forms:extract"

    @extend_schema(responses=PageAnswersSerializer)
    def get(self, request, page_answers_id):
        row = get_object_or_404(PageAnswers, pk=page_answers_id, candidate=_candidate(request))
        return Response({**PageAnswersSerializer(row).data, "notice": page.UNCHECKED_NOTICE})


class ExtensionTrackView(_ExtensionOnly, APIView):
    """Save the job on this page to the board, or mark it applied."""

    required_scope = "tracking:write"

    @extend_schema(request=TrackRequestSerializer, responses={200: dict, 201: dict})
    def post(self, request):
        body = TrackRequestSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        data = body.validated_data
        app, created = tracking.track_from_page(
            _candidate(request),
            url=data["url"],
            title=data["title"],
            organisation=data["organisation"],
            applied=data["applied"],
            job=page.listed_job(data["url"]),
        )
        return Response(
            {
                "id": str(app.pk),
                "title": app.title,
                "organisation": app.organisation,
                "state": app.state,
                "state_label": app.get_state_display(),
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
