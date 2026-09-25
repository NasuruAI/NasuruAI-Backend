"""Answer packs: request, shared form reading, storing answers.

Concurrency (job-queue.md §5, US-302): 200 candidates asking for packs on one
job each get their own build task, but the form is read once. The first build
enqueues a single-flight extraction and every build *waits* (rescheduled, no
worker held, no attempt spent) until the schema row exists. The unique
``(job, posting_hash)`` index backs the single-flight key.

Charging (job-queue.md §6): one ``answer_pack`` unit per candidate per job,
taken inside the build's first effect step, so a retried build is never
charged twice and regenerating after a profile change is free. The request
checks the quota first only to fail fast; the conditional update in
``billing.consume`` is the enforcement.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing import services as billing
from apps.billing.models import UsageLedger
from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.candidates.models import DESTINATIONS, ProfileFact
from apps.jobs import services as job_services
from apps.taskq.api import enqueue

from . import documents, extract, render
from .extension import find_job
from .models import Answer, AnswerPack, FormField, FormSchema, GeneratedDocument
from .signals import pack_ready

METER = "answer_pack"
#: Facts the writer may use. Nothing identifying (no passport, no contact details).
WRITER_KINDS = ("work", "education", "certification", "skill", "language", "test_score")


class PackError(Exception):
    code = "pack_error"


class NotEditable(PackError):
    code = "not_editable"


class CannotRegenerate(PackError):
    code = "cannot_regenerate"


def charge_key(candidate_id, job_id) -> str:
    return f"answer_pack:{candidate_id}:{job_id}"


def _already_paid(candidate, job) -> bool:
    return UsageLedger.objects.filter(
        meter=METER, key=charge_key(candidate.pk, job.pk), refunded=False
    ).exists()


def request_pack(candidate, job, *, owner=None) -> tuple[AnswerPack, bool]:
    """The pack for this job and the current profile: the existing one, or a new
    one being built. Raises :class:`billing.QuotaExceeded` early when there is
    clearly no allowance left."""
    candidate.refresh_from_db(fields=["profile_version"])
    live = AnswerPack.objects.exclude(status=AnswerPack.Status.FAILED)
    existing = live.filter(candidate=candidate, job=job, profile_version=candidate.profile_version).first()
    if existing is not None:
        return existing, False
    if not _already_paid(candidate, job):
        meter = billing.entitlements(candidate)["meters"][METER]
        if meter["remaining"] == 0:
            raise billing.QuotaExceeded(METER, meter["limit"], meter["used"])
    try:
        with transaction.atomic():
            pack = AnswerPack.objects.create(
                candidate=candidate, job=job, profile_version=candidate.profile_version
            )
            enqueued = enqueue(
                "answerpacks.build",
                {"pack_id": str(pack.pk)},
                singleflight_key=f"answerpacks.build:{pack.pk}",
                owner=owner,
                subject=f"candidate:{candidate.pk}",
            )
            pack.task_id = enqueued.id
            pack.save(update_fields=["task_id"])
    except IntegrityError:
        return live.get(candidate=candidate, job=job, profile_version=candidate.profile_version), False
    return pack, True


# ---------------------------------------------------------------------------
# The form, read once per posting version
# ---------------------------------------------------------------------------


def ensure_schema(job) -> FormSchema | None:
    """The schema for the job's current posting, or ``None`` after joining
    (or starting) the one extraction in flight."""
    version = extract.form_version(job)
    schema = FormSchema.objects.filter(job=job, posting_hash=version).first()
    if schema is not None:
        return schema
    with transaction.atomic():
        enqueue(
            "answerpacks.extract",
            {"job_id": str(job.pk), "version": version},
            singleflight_key=f"answerpacks.extract:{job.pk}:{version}",
            subject=f"job:{job.pk}",
        )
    return None


def store_schema(job_id, version: str, read: extract.ReadForm) -> str:
    """The schema and its fields commit together: nobody sees a form without its questions."""
    with transaction.atomic():
        schema, created = FormSchema.objects.get_or_create(
            job_id=job_id,
            posting_hash=version,
            defaults={
                "ats": read.ats,
                "extractor": read.extractor,
                "status": read.status,
                "source_url": read.source_url,
                "note": read.note,
                "error": read.error[:300],
            },
        )
        if created:
            FormField.objects.bulk_create([FormField(schema=schema, **field) for field in read.fields])
    return str(schema.pk)


# ---------------------------------------------------------------------------
# Building
# ---------------------------------------------------------------------------


def set_status(pack_id, status: str, schema_id=None) -> None:
    changes = {"status": status, "updated_at": timezone.now()}
    if schema_id is not None:
        changes["form_schema_id"] = schema_id
    AnswerPack.objects.filter(pk=pack_id).exclude(
        status__in=[AnswerPack.Status.READY, AnswerPack.Status.FAILED]
    ).update(**changes)


def store_answers(pack_id, answers: list[dict]) -> int:
    for item in answers:
        written = item["kind"] == Answer.Kind.WRITTEN
        Answer.objects.update_or_create(
            pack_id=pack_id,
            field_id=item["field_id"],
            defaults={
                "kind": item["kind"],
                "value": item.get("value", ""),
                "source": item.get("source", "")[:300],
                "fact_ids": item.get("fact_ids", []),
                "claims": item.get("claims", []),
                "draft": item.get("value", "") if written else "",
                "guidance": item.get("guidance", ""),
                "flagged": item.get("flagged", False),
            },
        )
    return len(answers)


def finish_pack(pack_id) -> str:
    AnswerPack.objects.filter(pk=pack_id).update(
        status=AnswerPack.Status.READY,
        completed_at=timezone.now(),
        error="",
        error_code="",
        updated_at=timezone.now(),
    )
    pack = AnswerPack.objects.values("candidate_id", "job_id").get(pk=pack_id)
    transaction.on_commit(lambda: pack_ready.send(sender=AnswerPack, pack_id=pack_id, **pack))
    return AnswerPack.Status.READY


def fail_pack(pack_id, code: str, reason: str, *, refund: bool = False) -> str:
    pack = AnswerPack.objects.get(pk=pack_id)
    AnswerPack.objects.filter(pk=pack_id).update(
        status=AnswerPack.Status.FAILED,
        error=reason[:300],
        error_code=code,
        completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if refund:
        billing.refund(METER, charge_key(pack.candidate_id, pack.job_id))
    return AnswerPack.Status.FAILED


def writer_facts(candidate) -> list[dict]:
    facts = candidate.facts.filter(status=ProfileFact.Status.CONFIRMED, kind__in=WRITER_KINDS).order_by(
        "kind", "created_at"
    )
    return [{"id": str(fact.pk), "kind": fact.kind, **fact.data} for fact in facts]


# ---------------------------------------------------------------------------
# The candidate's edits
# ---------------------------------------------------------------------------


def edit_answer(candidate, pack_id, answer_id, value: str) -> Answer:
    answer = (
        Answer.objects.select_related("field", "pack")
        .filter(pk=answer_id, pack_id=pack_id, pack__candidate=candidate)
        .first()
    )
    if answer is None:
        raise Answer.DoesNotExist
    if answer.kind == Answer.Kind.UPLOAD:
        raise NotEditable("This field takes a file, not text.")
    limit = answer.field.max_length
    if limit and len(value) > limit:
        raise NotEditable(f"This field takes at most {limit} characters.")
    # Going back to our draft word for word is not an edit; ``flagged`` stays
    # with the draft, so it applies again then.
    answer.value = value
    answer.edited = not (answer.draft and value == answer.draft)
    answer.save(update_fields=["value", "edited", "updated_at"])
    return answer


def regenerate(candidate, pack_id, answer_id, *, owner=None) -> Answer:
    """Write a written answer again. The text it replaces is kept in
    ``previous`` to compare. Asking while one is running returns the same."""
    answer = (
        Answer.objects.select_related("field", "pack")
        .filter(pk=answer_id, pack_id=pack_id, pack__candidate=candidate)
        .first()
    )
    if answer is None:
        raise Answer.DoesNotExist
    if answer.task_id is not None:
        return answer
    if answer.pack.status != AnswerPack.Status.READY:
        raise CannotRegenerate("Wait for the pack to finish first.")
    if answer.field.category != FormField.Category.FREE_TEXT:
        raise CannotRegenerate("Only written answers can be written again.")
    if answer.regenerations >= Answer.MAX_REGENERATIONS:
        raise CannotRegenerate(
            f"This answer has been written {Answer.MAX_REGENERATIONS + 1} times. Edit it yourself from here."
        )
    with transaction.atomic():
        enqueued = enqueue(
            "answerpacks.rewrite",
            {"answer_id": str(answer.pk)},
            singleflight_key=f"answerpacks.rewrite:{answer.pk}",
            owner=owner,
            subject=f"candidate:{candidate.pk}",
        )
        updated = Answer.objects.filter(pk=answer.pk, task_id__isnull=True).update(
            task_id=enqueued.id, updated_at=timezone.now()
        )
    answer.refresh_from_db()
    if not updated and answer.task_id is None:  # pragma: no cover - finished in between
        raise CannotRegenerate("That changed while you asked. Try again.")
    return answer


def store_rewrite(answer_id, result: dict | None) -> str:
    """The new text, with the one it replaces kept in ``previous``. Without a
    usable rewrite the answer stays as it was."""
    answer = Answer.objects.get(pk=answer_id)
    if answer.task_id is None:
        return "nothing to do"
    changes: dict = {"task_id": None, "updated_at": timezone.now()}
    if result is not None and result["kind"] == Answer.Kind.WRITTEN:
        changes.update(
            kind=Answer.Kind.WRITTEN,
            previous=answer.value,
            value=result["value"],
            draft=result["value"],
            source=result["source"][:300],
            fact_ids=result["fact_ids"],
            claims=result["claims"],
            flagged=result["flagged"],
            guidance=result["guidance"],
            edited=False,
            regenerations=answer.regenerations + 1,
        )
        outcome = "rewritten"
    else:
        outcome = "unchanged"
    Answer.objects.filter(pk=answer_id).update(**changes)
    return outcome


# ---------------------------------------------------------------------------
# A pack from any job link (web.md §8.2)
# ---------------------------------------------------------------------------

#: Application systems behind a sign-in: only the extension, on the page, can read them.
SIGN_IN_SYSTEMS = {
    "myworkdayjobs.com": "Workday",
    "myworkdaysite.com": "Workday",
    "successfactors.com": "SuccessFactors",
    "successfactors.eu": "SuccessFactors",
    "taleo.net": "Taleo",
    "icims.com": "iCIMS",
    "oraclecloud.com": "Oracle",
    "brassring.com": "BrassRing",
}
#: Public job boards we read forms from, once the job is one we list.
PUBLIC_BOARDS = {
    "boards.greenhouse.io": "Greenhouse",
    "job-boards.greenhouse.io": "Greenhouse",
    "jobs.lever.co": "Lever",
    "jobs.ashbyhq.com": "Ashby",
}


class LinkNotUsable(PackError):
    """``code``: ``needs_extension`` (behind a sign-in), ``not_listed`` (a
    public board, but not a job we've checked), ``unknown_site`` or
    ``failed_checks``. ``system`` names the application system when known."""

    def __init__(self, code: str, message: str, system: str = ""):
        super().__init__(message)
        self.code, self.system = code, system


def _system(host: str, systems: dict[str, str]) -> str:
    return next(
        (name for domain, name in systems.items() if host == domain or host.endswith("." + domain)), ""
    )


def pack_for_url(candidate, url: str, *, owner=None) -> tuple[AnswerPack, bool]:
    """A pack for the job behind a pasted link, when it's a job we list.
    Otherwise :class:`LinkNotUsable` says why and what to do instead."""
    host = (urlsplit(url if "://" in url else f"https://{url}").hostname or "").lower().removeprefix("www.")
    job = find_job(url)
    if job is not None:
        listed = job_services.listing_queryset(include_caution=True).filter(pk=job.pk).first()
        if listed is None:
            raise LinkNotUsable(
                "failed_checks",
                "This job didn't pass our checks, so we won't prepare answers for it. "
                "If you have an offer from them, check it with the offer checker.",
            )
        return request_pack(candidate, listed, owner=owner)
    if system := _system(host, SIGN_IN_SYSTEMS):
        raise LinkNotUsable(
            "needs_extension",
            f"This form is on {system}, which needs you to sign in. Open it with the Nasuru extension "
            "and it answers the form on the page.",
            system,
        )
    if system := _system(host, PUBLIC_BOARDS):
        raise LinkNotUsable(
            "not_listed",
            f"We haven't checked this {system} job yet, so we can't prepare a full pack here. "
            "The Nasuru extension fills your details on the page, and we check new jobs every day.",
            system,
        )
    raise LinkNotUsable(
        "unknown_site",
        "We don't recognise this site's application form. The Nasuru extension can still fill your "
        "details on the page.",
    )


# ---------------------------------------------------------------------------
# CVs and cover letters (M3-8)
# ---------------------------------------------------------------------------

DOCUMENT_METER = "cv"


class NoDestination(PackError):
    code = "no_destination"


class JobRequired(PackError):
    code = "job_required"


def document_key(candidate_id, job_id, country: str, kind: str) -> str:
    return f"cv:{candidate_id}:{job_id or country}:{kind}"


def request_document(
    candidate, *, kind: str, job=None, country: str = "", include_personal_details: bool = False, owner=None
) -> tuple[GeneratedDocument, bool]:
    if kind == GeneratedDocument.Kind.COVER_LETTER and job is None:
        raise JobRequired("A cover letter is written for a particular job.")
    if job is not None:
        country = job.country
    if not country:
        active = candidate_services.active_destination(candidate)
        country = active.country if active else ""
    if country not in DESTINATIONS:
        raise NoDestination("Choose a destination first, or pick the country whose format you want.")
    include = include_personal_details and documents.format_for(country).personal_details_allowed
    candidate.refresh_from_db(fields=["profile_version"])
    inputs = {
        "candidate": candidate,
        "job": job,
        "kind": kind,
        "country": country,
        "include_personal_details": include,
        "profile_version": candidate.profile_version,
    }
    live = GeneratedDocument.objects.exclude(status=GeneratedDocument.Status.FAILED)
    existing = live.filter(**inputs).first()
    if existing is not None:
        return existing, False
    key = document_key(candidate.pk, job.pk if job else None, country, kind)
    if not UsageLedger.objects.filter(meter=DOCUMENT_METER, key=key, refunded=False).exists():
        meter = billing.entitlements(candidate)["meters"][DOCUMENT_METER]
        if meter["remaining"] == 0:
            raise billing.QuotaExceeded(DOCUMENT_METER, meter["limit"], meter["used"])
    try:
        with transaction.atomic():
            document = GeneratedDocument.objects.create(**inputs)
            enqueued = enqueue(
                "answerpacks.generate_document",
                {"document_id": str(document.pk)},
                singleflight_key=f"answerpacks.document:{document.pk}",
                owner=owner,
                subject=f"candidate:{candidate.pk}",
            )
            document.task_id = enqueued.id
            document.save(update_fields=["task_id"])
    except IntegrityError:
        return live.get(**inputs), False
    return document, True


def build_content(document_id) -> dict | None:
    document = GeneratedDocument.objects.select_related("candidate__user", "job__employer").get(
        pk=document_id
    )
    fmt = documents.format_for(document.country)
    subject = f"candidate:{document.candidate_id}"
    if document.kind == GeneratedDocument.Kind.COVER_LETTER:
        return documents.letter_content(document.candidate, document.job, fmt, subject=subject)
    return documents.cv_content(
        document.candidate,
        document.job,
        fmt,
        include_personal_details=document.include_personal_details,
        subject=subject,
    )


def render_document(document_id, content: dict) -> str:
    """Fit the format's page count (fewer duties per role, older roles first),
    then store the PDF and the DOCX of the same content."""
    document = GeneratedDocument.objects.get(pk=document_id)
    fmt = documents.format_for(document.country)
    if content["kind"] == "cover_letter":
        pdf, pages = render.letter_pdf(content, fmt.paper)
        docx, fitted, over = render.letter_docx(content, fmt.paper), content, pages > 1
    else:
        fitted, over = content, True
        for bullets in (6, 5, 4, 3, 2, 1, 0):
            fitted = documents.shrink(content, bullets)
            pdf, pages = render.cv_pdf(fitted, fmt.paper)
            if pages <= fmt.pages:
                over = False
                break
        docx = render.cv_docx(fitted, fmt.paper)
    vault.save(document.pdf, f"{document.pk}.pdf", document.candidate, pdf)
    vault.save(document.docx, f"{document.pk}.docx", document.candidate, docx)
    document.content, document.pages, document.over_length = fitted, pages, over
    document.flagged, document.guidance = bool(content.get("flagged")), content.get("guidance", "")
    if over:
        limit = "one page" if fmt.pages == 1 else f"{fmt.pages} pages"
        document.guidance = (
            document.guidance + f" This runs past the usual {limit}; consider trimming older roles."
        ).strip()
    document.status = GeneratedDocument.Status.READY
    document.save()
    return GeneratedDocument.Status.READY


def fail_document(document_id, code: str, reason: str, *, refund: bool = False) -> str:
    document = GeneratedDocument.objects.get(pk=document_id)
    GeneratedDocument.objects.filter(pk=document_id).update(
        status=GeneratedDocument.Status.FAILED, error=reason[:300], error_code=code, updated_at=timezone.now()
    )
    if refund:
        billing.refund(
            DOCUMENT_METER,
            document_key(document.candidate_id, document.job_id, document.country, document.kind),
        )
    return GeneratedDocument.Status.FAILED


def delete_document(document: GeneratedDocument) -> None:
    for stored in (document.pdf, document.docx):
        if stored:
            stored.delete(save=False)
    document.delete()
