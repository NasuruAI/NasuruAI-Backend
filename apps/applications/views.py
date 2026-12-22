import uuid

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet, ReadOnlyModelViewSet

from apps.accounts.permissions import (
    HasAdminPermission,
    is_staff_user,
)
from apps.answerpacks import documents as document_formats
from apps.answerpacks import services as pack_services
from apps.billing import services as billing
from apps.core import audit
from apps.core.auth import authenticated_user, request_dict

from . import answers, reminders
from . import sources as item_sources
from .models import (
    Application,
    ChecklistItemInstance,
    DocumentUpload,
    StudentDocument,
)
from .serializers import (
    AnswerItemSerializer,
    ApplicationSerializer,
    AttachSourceSerializer,
    ChecklistItemSerializer,
    ChecklistSerializer,
    ItemSourcesSerializer,
    ReviewItemSerializer,
    SourceDocumentSerializer,
    StaffApplicationSerializer,
    StudentDocumentSerializer,
    UploadDocumentSerializer,
)
from .services import ensure_checklist, generate_checklist, preview_resync, resync_checklist
from .validation import check_document


class ApplicationViewSet(ModelViewSet):
    """A student's applications. Checklist generation happens on create."""

    permission_classes = [IsAuthenticated]
    filterset_fields = ["status", "school", "programme", "intake"]
    ordering_fields = ["created_at", "target_submission_date"]

    def get_serializer_class(self):
        return StaffApplicationSerializer if is_staff_user(self.request.user) else ApplicationSerializer

    def get_queryset(self):
        qs = (
            Application.objects.select_related("school__country", "programme", "student__user", "checklist")
            .filter(archived_at__isnull=True)
            .order_by("-created_at")
        )
        user = self.request.user
        if is_staff_user(user):
            return qs
        if not user.is_authenticated:
            return qs.none()
        # A student sees only their own applications — enforced in the queryset,
        # so no object-level check can be forgotten on a new action.
        return qs.filter(student__user=user)

    @transaction.atomic
    def perform_create(self, serializer):
        """Create the application and snapshot its checklist in one transaction.

        ``student`` is read-only on the serializer so a student can never post
        an application onto someone else's account; staff name the student
        explicitly in the request body instead.
        """
        from rest_framework.exceptions import ValidationError as DRFValidationError

        from apps.accounts.models import StudentProfile

        user = self.request.user
        if is_staff_user(user):
            student_id = request_dict(self.request).get("student")
            student = StudentProfile.objects.filter(pk=student_id).first() if student_id else None
            if student is None:
                raise DRFValidationError({"student": ["Name the student this application belongs to."]})
        else:
            student = authenticated_user(self.request).student_profile
            programme = serializer.validated_data.get("programme")
            if programme is not None and (
                Application.objects.filter(student=student, programme=programme, archived_at__isnull=True)
                .exclude(status__in=Application.CLOSED_STATUSES)
                .exists()
            ):
                raise DRFValidationError(
                    {"programme": ["You already have an application for this programme."]}
                )

        application = serializer.save(student=student)
        try:
            generate_checklist(application, user=user)
        except DjangoValidationError:
            # A school with no published requirement set yet is a real state:
            # the application exists and staff generate the checklist later.
            pass
        # Deadline reminders start now, not at the next daily run, so a
        # deadline days away is still announced in time.
        transaction.on_commit(lambda: reminders.sync(application))

    @action(detail=True, methods=["get"])
    def checklist(self, request, pk=None):
        application = self.get_object()
        # Generate on first read for applications that have none yet (e.g. a
        # catalogue school created before its requirement set existed), so a
        # stuck application repairs itself the moment it is opened.
        checklist = ensure_checklist(application, user=request.user)
        if checklist is None:
            return Response(
                {"detail": "No checklist has been generated for this application yet."},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response(ChecklistSerializer(checklist).data)

    @action(
        detail=True, methods=["post"], url_path="generate-checklist", permission_classes=[HasAdminPermission]
    )
    def generate(self, request, pk=None):
        try:
            checklist = generate_checklist(self.get_object(), user=request.user)
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages[0] if exc.messages else str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(ChecklistSerializer(checklist).data, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="resync-checklist",
        permission_classes=[HasAdminPermission],
    )
    def resync(self, request, pk=None):
        """GET previews the change; POST applies it.

        Re-sync is never automatic (plan §4.3) — staff see exactly what would
        change before a student's checklist moves.
        """
        checklist = getattr(self.get_object(), "checklist", None)
        if checklist is None:
            return Response({"detail": "No checklist to re-sync."}, status=status.HTTP_404_NOT_FOUND)
        try:
            if request.method == "GET":
                return Response(preview_resync(checklist).as_dict())
            report = resync_checklist(
                checklist,
                user=request.user,
                remove_obsolete=bool(request.data.get("remove_obsolete", False)),
            )
        except DjangoValidationError as exc:
            return Response(
                {"detail": exc.messages[0] if exc.messages else str(exc)},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(report.as_dict())

    @action(detail=True, methods=["post"], url_path="status", permission_classes=[HasAdminPermission])
    def set_status(self, request, pk=None):
        application = self.get_object()
        new_status = request.data.get("status")
        if new_status not in Application.Status.values:
            return Response({"status": ["Unknown status."]}, status=status.HTTP_400_BAD_REQUEST)

        application.set_status(new_status, user=request.user, note=request.data.get("note", ""))
        # Submitted, withdrawn or closed: no more "applications close in…".
        reminders.sync(application)

        from apps.notifications.services import notify_application_status

        notify_application_status(application, request.data.get("note", ""))

        # Milestone-triggered referral rewards (plan §6.1).
        if new_status in {Application.Status.OFFER, Application.Status.ENROLLED}:
            from apps.referrals.models import ReferralEvent
            from apps.referrals.services import record_milestone

            record_milestone(
                application,
                ReferralEvent.Type.OFFER
                if new_status == Application.Status.OFFER
                else ReferralEvent.Type.ENROLLED,
            )
        return Response(self.get_serializer(application).data)


class ChecklistItemViewSet(ReadOnlyModelViewSet):
    """Checklist items, plus the upload and review actions."""

    serializer_class = ChecklistItemSerializer
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_fields = ["status", "category_slug", "is_required", "priority"]
    ordering_fields = ["updated_at", "due_date", "category_order"]

    def get_queryset(self):
        qs = ChecklistItemInstance.objects.filter(is_active=True).select_related(
            "checklist__application__school",
            "checklist__application__student__user",
            "document__current_upload",
        )
        user = self.request.user
        if not is_staff_user(user):
            if not user.is_authenticated:
                return qs.none()
            qs = qs.filter(checklist__application__student__user=user)
        if application_id := self.request.query_params.get("application"):
            qs = qs.filter(checklist__application_id=application_id)
        return qs.order_by("category_order", "display_order")

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def upload(self, request, pk=None):
        """Attach a document to a checklist item.

        A new upload always becomes a new version of the vault document — the
        previously reviewed file is never overwritten, so a rejection dispute
        stays answerable.
        """
        item = self.get_object()
        if is_staff_user(request.user) and not request.user.is_superuser:
            return Response({"detail": "Uploads are made by the student."}, status=status.HTTP_403_FORBIDDEN)

        serializer = UploadDocumentSerializer(data=request.data, context={"item": item})
        serializer.is_valid(raise_exception=True)
        student = item.checklist.application.student

        # Set when a fresh file is uploaded, so we can validate its bytes before
        # the item goes to review. A reused vault document was already checked.
        fresh_content: bytes | None = None
        fresh_content_type = ""

        if document_id := serializer.validated_data.get("document_id"):
            document = StudentDocument.objects.filter(pk=document_id, student=student).first()
            if document is None:
                return Response({"document_id": ["Document not found."]}, status=status.HTTP_404_NOT_FOUND)
        else:
            upload_file = serializer.validated_data["file"]
            # Read the bytes once, up front: the FileField save and the checksum
            # both consume the stream, and we need a copy to validate against.
            fresh_content = upload_file.read()
            fresh_content_type = getattr(upload_file, "content_type", "") or ""
            upload_file.seek(0)
            document = _document_for_item(item, student, serializer.validated_data.get("title", ""))
            next_version = (document.uploads.count() or 0) + 1

            DocumentUpload.objects.filter(document=document, status=DocumentUpload.Status.PENDING).update(
                status=DocumentUpload.Status.SUPERSEDED
            )

            upload = DocumentUpload.objects.create(
                document=document,
                version=next_version,
                file=upload_file,
                original_filename=upload_file.name[:255],
                content_type=getattr(upload_file, "content_type", "")[:100],
                size_bytes=upload_file.size,
                checksum_sha256=DocumentUpload.compute_checksum(upload_file),
                uploaded_by=request.user,
            )
            document.current_upload = upload
            document.save(update_fields=["current_upload", "updated_at"])

        item.document = document
        if data := serializer.validated_data.get("data"):
            item.data = {**item.data, **data}

        # Auto-validate a fresh document against its type's standard. A clear
        # mismatch (wrong kind of file) is bounced back to the student with a
        # reason instead of queuing a human review. Unreadable files and forms
        # fall through to review untouched.
        reject_reason = ""
        if fresh_content is not None and item.evidence_type == "document":
            ok, reason = check_document(item, fresh_content, fresh_content_type)
            if not ok:
                reject_reason = reason

        if reject_reason:
            item.status = ChecklistItemInstance.Status.REJECTED
            item.rejection_reason = reject_reason
        else:
            item.status = ChecklistItemInstance.Status.PENDING_REVIEW
            item.rejection_reason = ""
        item.save(update_fields=["document", "data", "status", "rejection_reason", "updated_at"])
        item.checklist.recalculate()

        audit.record(
            "update",
            target=item,
            actor=request.user,
            metadata={"document_id": str(document.pk), "auto_rejected": bool(reject_reason)},
            target_label=f"Upload for {item.label}",
        )
        return Response(ChecklistItemSerializer(item).data, status=status.HTTP_201_CREATED)

    @extend_schema(request=AnswerItemSerializer, responses={200: ChecklistItemSerializer})
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def answer(self, request, pk=None):
        """Save a student's answers to an item's questions, or mark a task done.

        Either way the item goes to staff for review, like an upload. Answers
        are checked against the item's own snapshotted questions. A document +
        form item waits for its file before it's reviewed.
        """
        item = self.get_object()
        if is_staff_user(request.user) and not request.user.is_superuser:
            return Response({"detail": "Answers are given by the student."}, status=status.HTTP_403_FORBIDDEN)
        Status = ChecklistItemInstance.Status
        if item.status in (Status.VERIFIED, Status.WAIVED, Status.NOT_APPLICABLE):
            return Response(
                {"detail": "This requirement is already settled."}, status=status.HTTP_409_CONFLICT
            )
        asks = answers.questions(item.data_spec)
        if item.evidence_type not in ("form", "document_and_form", "task") or (
            item.evidence_type != "task" and not asks
        ):
            return Response(
                {"detail": "This requirement has no questions to answer."}, status=status.HTTP_400_BAD_REQUEST
            )
        body = AnswerItemSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        if asks:
            item.data = answers.clean_answers(item.data_spec, body.validated_data.get("data") or {})
        item.student_note = body.validated_data.get("note", item.student_note)
        waiting_for_file = item.evidence_type == "document_and_form" and not item.document_id
        item.status = Status.IN_PROGRESS if waiting_for_file else Status.PENDING_REVIEW
        item.rejection_reason = ""
        item.save(update_fields=["data", "student_note", "status", "rejection_reason", "updated_at"])
        item.checklist.recalculate()
        audit.record(
            "update",
            target=item,
            actor=request.user,
            metadata={"answered": sorted(item.data)},
            target_label=f"Answers for {item.label}",
        )
        return Response(ChecklistItemSerializer(item).data)

    @action(detail=True, methods=["post"], permission_classes=[HasAdminPermission])
    def review(self, request, pk=None):
        """Verify, reject or waive an item. The review queue's write endpoint."""
        item = self.get_object()
        serializer = ReviewItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        decision = serializer.validated_data["status"]
        reason = serializer.validated_data.get("reason", "")

        try:
            item.set_status(decision, user=request.user, reason=reason)
        except DjangoValidationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        # The vault document carries the same verdict, so a shared document is
        # not re-reviewed for every school that asks for it.
        upload = item.document.current_upload if item.document_id else None
        if upload:
            mapping = {
                ChecklistItemInstance.Status.VERIFIED: DocumentUpload.Status.VERIFIED,
                ChecklistItemInstance.Status.REJECTED: DocumentUpload.Status.REJECTED,
            }
            if decision in mapping:
                upload.status = mapping[decision]
                upload.reviewed_by = request.user
                upload.reviewed_at = timezone.now()
                upload.rejection_reason = reason
                upload.reviewer_note = serializer.validated_data.get("reviewer_note", "")
                upload.save()

        from apps.notifications.services import notify_document_rejected, notify_document_verified

        if decision == ChecklistItemInstance.Status.REJECTED:
            notify_document_rejected(item, reason)
        elif decision == ChecklistItemInstance.Status.VERIFIED:
            notify_document_verified(item)

        return Response(ChecklistItemSerializer(item).data)

    def _own_item(self, request):
        """The item, when it's the requester's own application: building and
        attaching use the student's own profile, never a staff member's."""
        item = self.get_object()
        if item.checklist.application.student.user_id != request.user.pk:
            return None
        return item

    @extend_schema(responses={200: ItemSourcesSerializer})
    @action(detail=True, methods=["get"])
    def sources(self, request, pk=None):
        """Documents the student already has that could meet this requirement
        (from onboarding, written by Nasuru, or sent with another
        application), and what Nasuru can write for it."""
        item = self._own_item(request)
        if item is None:
            return Response({"detail": "Only the student can see this."}, status=status.HTTP_403_FORBIDDEN)
        found = item_sources.sources(item, request.user)
        return Response(ItemSourcesSerializer(_sources_payload(found)).data)

    @extend_schema(request=AttachSourceSerializer, responses={200: ChecklistItemSerializer})
    @action(detail=True, methods=["post"])
    def attach(self, request, pk=None):
        """Use a document the student already has for this requirement; it goes
        for review like an upload."""
        item = self._own_item(request)
        if item is None:
            return Response(
                {"detail": "Documents are added by the student."}, status=status.HTTP_403_FORBIDDEN
            )
        body = AttachSourceSerializer(data=request.data)
        body.is_valid(raise_exception=True)
        try:
            item = item_sources.attach(
                item, request.user, body.validated_data["origin"], body.validated_data["id"]
            )
        except item_sources.SourceError as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        audit.record(
            "update",
            target=item,
            actor=request.user,
            metadata={"origin": body.validated_data["origin"], "source_id": str(body.validated_data["id"])},
            target_label=f"Existing document for {item.label}",
        )
        return Response(ChecklistItemSerializer(item).data)

    @extend_schema(request=None, responses={202: SourceDocumentSerializer, 200: SourceDocumentSerializer})
    @action(detail=True, methods=["post"])
    def build(self, request, pk=None):
        """Have Nasuru write this requirement's document (a CV, a statement of
        purpose) from the student's profile, in the destination's convention.
        Written in the background: poll the sources until it's ready."""
        item = self._own_item(request)
        if item is None:
            return Response({"detail": "Only the student can do this."}, status=status.HTTP_403_FORBIDDEN)
        try:
            document, created = item_sources.build(item, request.user)
        except item_sources.SourceError as exc:
            return Response({"detail": str(exc)}, status=exc.status)
        except billing.QuotaExceeded as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_402_PAYMENT_REQUIRED)
        except pack_services.PackError as exc:
            return Response({"detail": str(exc), "code": exc.code}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            SourceDocumentSerializer(_generated_row(document)).data,
            status=status.HTTP_202_ACCEPTED if created else status.HTTP_200_OK,
        )


def _generated_row(document) -> dict:
    where = (
        document.programme.school.name
        if document.programme_id
        else document_formats.format_for(document.country).title
    )
    return {
        "origin": "generated",
        "id": document.pk,
        "title": document.get_kind_display(),
        "detail": f"Written by Nasuru from your profile · {where}",
        "status": document.status,
        "country": document.country,
        "created_at": document.created_at,
    }


def _sources_payload(found) -> dict:
    rows = [_generated_row(d) for d in found.generated]
    rows += [
        {
            "origin": "vault",
            "id": d.pk,
            "title": d.label or d.get_kind_display(),
            "detail": f"From your profile · {d.original_filename}",
            "status": "ready",
            "country": "",
            "created_at": d.created_at,
        }
        for d in found.vault
    ]
    rows += [
        {
            "origin": "previous",
            "id": d.pk,
            "title": d.title,
            "detail": f"Sent with another application · {d.current_upload.original_filename}",
            "status": "ready",
            "country": "",
            "created_at": d.current_upload.created_at,
        }
        for d in found.previous
    ]
    builder_label = {"cv": "CV", "statement": "Statement of purpose"}.get(found.builder, "")
    builder_format = ""
    if found.builder == "cv":
        builder_format = document_formats.format_for(found.country).title
    elif found.builder == "statement":
        builder_format = document_formats.statement_style(found.country).title
    return {
        "builder": found.builder,
        "builder_label": builder_label,
        "builder_format": builder_format,
        "country": found.country,
        "documents": rows,
    }


def _document_for_item(item: ChecklistItemInstance, student, title: str) -> StudentDocument:
    """Find or create the vault entry this item's upload belongs to.

    Shareable items (passport, WAEC) reuse one vault entry across every
    application; everything else gets its own.
    """
    if item.shareable_key:
        document, _ = StudentDocument.objects.get_or_create(
            student=student,
            shareable_key=item.shareable_key,
            defaults={"title": title or item.label},
        )
        return document
    if item.document is not None:
        return item.document
    return StudentDocument.objects.create(student=student, title=title or item.label)


class ReviewQueueViewSet(ReadOnlyModelViewSet):
    """
    The document review queue (plan §7.4).

    A first-class, cross-student list rather than something buried inside each
    profile — this is the screen the team lives in daily.
    """

    serializer_class = ChecklistItemSerializer
    permission_classes = [HasAdminPermission]
    required_admin_permission = "can_review_documents"
    filterset_fields = ["status", "category_slug", "priority"]
    search_fields = ["label", "checklist__application__student__user__email"]
    ordering_fields = ["updated_at", "due_date", "priority"]

    def get_queryset(self):
        qs = (
            ChecklistItemInstance.objects.filter(is_active=True)
            .select_related(
                "checklist__application__student__user",
                "checklist__application__school",
                "document__current_upload",
            )
            .order_by("updated_at")  # oldest waiting first
        )
        if self.request.query_params.get("status"):
            return qs
        # Default view: what actually needs a decision.
        return qs.filter(
            Q(status=ChecklistItemInstance.Status.PENDING_REVIEW)
            | Q(status=ChecklistItemInstance.Status.UPLOADED)
        )


class StudentDocumentViewSet(ModelViewSet):
    """The student's document vault (plan §8.4)."""

    serializer_class = StudentDocumentSerializer
    # Open to any authenticated student. Ownership is enforced by get_queryset
    # (student__user=user) and perform_create; there is no longer a paywall.
    permission_classes = [IsAuthenticated]
    parser_classes = [MultiPartParser, FormParser, JSONParser]
    filterset_fields = ["shareable_key", "category"]
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self):
        qs = StudentDocument.objects.filter(archived_at__isnull=True).select_related(
            "current_upload", "student__user"
        )
        user = self.request.user
        if not is_staff_user(user):
            if not user.is_authenticated:
                return qs.none()
            qs = qs.filter(student__user=user)
        elif student_id := self.request.query_params.get("student"):
            try:
                qs = qs.filter(student_id=uuid.UUID(student_id))
            except ValueError:
                return qs.none()  # not an id at all: nothing matches, rather than a 500
        return qs.order_by("-updated_at")

    def perform_create(self, serializer):
        serializer.save(student=authenticated_user(self.request).student_profile)

    def perform_destroy(self, instance):
        # Documents are archived, not deleted — they may be evidence in a
        # rejection dispute or needed for accreditation review (plan §10).
        instance.archive(reason="Removed by student")
        audit.record("archive", target=instance, actor=self.request.user)
