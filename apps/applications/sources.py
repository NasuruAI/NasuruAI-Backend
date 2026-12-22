"""Where a checklist requirement can come from, besides a fresh upload.

A student has usually given us much of an application already: the passport,
degree and transcript uploaded during onboarding (the candidate vault), a CV
or statement of purpose written by Nasuru from their profile, or the same
document sent for an earlier application. This module matches a requirement
to those, copies one in on request, and starts Nasuru writing the ones it can
write (a CV, a statement of purpose) in the destination's convention.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from django.core.files.base import ContentFile
from django.db import transaction
from django.utils.text import slugify

from apps.answerpacks import services as pack_services
from apps.answerpacks.models import GeneratedDocument
from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.candidates.models import DESTINATIONS, CandidateDocument, DocumentAccess

from .models import ChecklistItemInstance, DocumentUpload, StudentDocument

Kind = CandidateDocument.Kind
SETTLED = (
    ChecklistItemInstance.Status.VERIFIED,
    ChecklistItemInstance.Status.WAIVED,
    ChecklistItemInstance.Status.NOT_APPLICABLE,
)

#: A requirement's type (its shareable key, else its slugified label) to the
#: candidate-vault kinds that satisfy it.
VAULT_KINDS: dict[str, tuple[str, ...]] = {
    "passport": (Kind.PASSPORT,),
    "degree": (Kind.DEGREE,),
    "transcript": (Kind.TRANSCRIPT,),
    "cv": (Kind.CV,),
    "english_test": (Kind.LANGUAGE_TEST,),
    "language_test": (Kind.LANGUAGE_TEST,),
    "proof_of_funds": (Kind.BANK_STATEMENT,),
    "bank_statement": (Kind.BANK_STATEMENT,),
    "police_certificate": (Kind.POLICE_CERTIFICATE,),
    "tb_certificate": (Kind.TB_CERTIFICATE,),
}

#: When the type isn't one we know, words in the label decide.
_LABEL_RULES: tuple[tuple[re.Pattern, str], ...] = (
    (re.compile(r"\bpassport\b(?!.*photo)", re.I), "passport"),
    (re.compile(r"\btranscript", re.I), "transcript"),
    (re.compile(r"\b(degree|diploma) certificate", re.I), "degree"),
    (re.compile(r"\b(cv|resume|résumé|curriculum vitae|lebenslauf)\b", re.I), "cv"),
    (
        re.compile(r"\b(ielts|toefl|pte|duolingo|english (language )?test|language test)\b", re.I),
        "english_test",
    ),
    (re.compile(r"\b(proof of funds|bank statement|blocked account)\b", re.I), "proof_of_funds"),
    (re.compile(r"\bpolice (certificate|clearance)\b", re.I), "police_certificate"),
    (re.compile(r"\btb (test|certificate)\b", re.I), "tb_certificate"),
    (
        re.compile(
            r"\b(statement of purpose|personal statement|motivation(al)? letter|motivationsschreiben|sop)\b",
            re.I,
        ),
        "statement",
    ),
)

#: The requirement types Nasuru can write from the profile.
BUILDERS = {"cv": GeneratedDocument.Kind.CV, "statement": GeneratedDocument.Kind.STATEMENT}


def item_type(item: ChecklistItemInstance) -> str:
    key = item.shareable_key or ""
    if key in VAULT_KINDS or key in BUILDERS:
        return key
    for pattern, kind in _LABEL_RULES:
        if pattern.search(item.label):
            return kind
    return key or slugify(item.label).replace("-", "_")


def takes_file(item: ChecklistItemInstance) -> bool:
    return item.evidence_type in ("document", "document_and_form")


@dataclass
class Sources:
    builder: str  # "cv", "statement" or ""
    country: str
    vault: list[CandidateDocument]
    generated: list[GeneratedDocument]
    previous: list[StudentDocument]


def _country(application) -> str:
    country = application.school.country
    return country.iso_code.upper() if country is not None else ""


def _generated(candidate, kind: str, application) -> list[GeneratedDocument]:
    docs = GeneratedDocument.objects.filter(candidate=candidate, kind=kind).exclude(
        status=GeneratedDocument.Status.FAILED
    )
    if kind == GeneratedDocument.Kind.STATEMENT:
        docs = docs.filter(programme=application.programme)
    else:
        # A general CV (not tailored to a job): this destination's first.
        docs = docs.filter(job__isnull=True)
    country = _country(application)
    ordered = sorted(docs.select_related("programme__school")[:20], key=lambda d: d.country != country)
    return ordered[:5]


def sources(item: ChecklistItemInstance, user) -> Sources:
    application = item.checklist.application
    kind = item_type(item)
    candidate = candidate_services.get_or_create_candidate(user)
    vault_kinds = VAULT_KINDS.get(kind, ())
    vault_docs = (
        list(candidate.documents.filter(kind__in=vault_kinds).order_by("-created_at")[:5])
        if vault_kinds
        else []
    )
    builder = kind if kind in BUILDERS else ""
    generated = _generated(candidate, BUILDERS[builder], application) if builder else []
    previous: list[StudentDocument] = []
    if item.shareable_key:
        earlier = StudentDocument.objects.filter(
            student=application.student,
            shareable_key=item.shareable_key,
            current_upload__isnull=False,
        ).select_related("current_upload")
        if item.document_id:
            earlier = earlier.exclude(pk=item.document_id)
        previous = list(earlier)
    return Sources(builder, _country(application), vault_docs, generated, previous)


class SourceError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _store(
    item: ChecklistItemInstance, user, content: bytes, filename: str, content_type: str
) -> StudentDocument:
    """A new version of the item's vault entry holding ``content``."""
    from .views import _document_for_item  # the upload endpoint's own rule

    student = item.checklist.application.student
    document = _document_for_item(item, student, "")
    DocumentUpload.objects.filter(document=document, status=DocumentUpload.Status.PENDING).update(
        status=DocumentUpload.Status.SUPERSEDED
    )
    upload_file = ContentFile(content, name=filename)
    upload = DocumentUpload.objects.create(
        document=document,
        version=document.uploads.count() + 1,
        file=upload_file,
        original_filename=filename[:255],
        content_type=content_type[:100],
        size_bytes=len(content),
        checksum_sha256=DocumentUpload.compute_checksum(upload_file),
        uploaded_by=user,
    )
    document.current_upload = upload
    document.save(update_fields=["current_upload", "updated_at"])
    return document


@transaction.atomic
def attach(item: ChecklistItemInstance, user, origin: str, source_id) -> ChecklistItemInstance:
    """Put a document the student already has on this requirement and send it
    for review. ``origin`` is "vault", "generated" or "previous"."""
    if not takes_file(item):
        raise SourceError("This requirement doesn't take a document.")
    if item.status in SETTLED:
        raise SourceError("This requirement is already settled.", status=409)
    found = sources(item, user)
    candidate = candidate_services.get_or_create_candidate(user)
    if origin == "vault":
        vault_doc = next((d for d in found.vault if str(d.pk) == str(source_id)), None)
        if vault_doc is None:
            raise SourceError("That document isn't one we can use here.", status=404)
        content = candidate_services.read_document(
            candidate, vault_doc, actor=user, action=DocumentAccess.Action.SHARE
        )
        document = _store(item, user, content, vault_doc.original_filename, vault_doc.content_type)
    elif origin == "generated":
        generated = next((d for d in found.generated if str(d.pk) == str(source_id)), None)
        if generated is None:
            raise SourceError("That document isn't one we can use here.", status=404)
        if generated.status != GeneratedDocument.Status.READY or not generated.pdf:
            raise SourceError("Wait for it to finish first.", status=409)
        content = vault.read(generated.pdf, candidate)
        name = slugify(f"{user.get_full_name() or 'Nasuru'} {generated.get_kind_display()}") or "document"
        document = _store(item, user, content, f"{name}.pdf", "application/pdf")
    elif origin == "previous":
        earlier = next((d for d in found.previous if str(d.pk) == str(source_id)), None)
        if earlier is None:
            raise SourceError("That document isn't one we can use here.", status=404)
        document = earlier
    else:
        raise SourceError("Choose where the document comes from.")

    item.document = document
    if item.evidence_type == "document_and_form" and item.data_spec and not item.data:
        item.status = ChecklistItemInstance.Status.IN_PROGRESS  # the questions are still to answer
    else:
        item.status = ChecklistItemInstance.Status.PENDING_REVIEW
    item.rejection_reason = ""
    item.save(update_fields=["document", "status", "rejection_reason", "updated_at"])
    item.checklist.recalculate()
    return item


def build(item: ChecklistItemInstance, user) -> tuple[GeneratedDocument, bool]:
    """Start Nasuru writing this requirement's document from the profile, in
    the destination's convention. Raises the answer-pack errors (no profile
    destination, quota) for the view to turn into responses."""
    kind = item_type(item)
    if kind not in BUILDERS:
        raise SourceError("Nasuru can't write this one. Upload it instead.")
    application = item.checklist.application
    candidate = candidate_services.get_or_create_candidate(user)
    country = _country(application)
    return pack_services.request_document(
        candidate,
        kind=BUILDERS[kind],
        programme=application.programme if kind == "statement" else None,
        # Outside our destinations, a CV falls back to the profile's destination.
        country=country if country in DESTINATIONS else "",
        owner=user,
    )
