"""Task kinds for answer packs."""

from apps.billing import services as billing
from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.ingestion import http as ingest_http
from apps.jobs.models import Job
from apps.taskq.errors import Waiting
from apps.taskq.registry import task

from . import extract, fill, page, services, write
from .models import Answer, AnswerPack, FormField, FormSchema, GeneratedDocument, PageAnswers

FAILURE_MESSAGES: dict[str, str] = {
    FormSchema.Status.UNSUPPORTED: "form_unsupported",
    FormSchema.Status.FAILED: "form_failed",
}


@task("answerpacks.extract", queue="ingest", max_attempts=4, lease_seconds=120, priority=1)
def extract_form(ctx):
    """Read one job's form. Single-flight per posting version: every build for
    the job waits on this one run."""
    job = Job.objects.filter(pk=ctx.payload["job_id"]).first()
    if job is None:
        return {"outcome": "gone"}
    try:
        read = extract.read_form(job)
    except ingest_http.SourceFailed as exc:
        if not ctx.is_last_attempt:
            raise
        read = extract.ReadForm(
            status=FormSchema.Status.FAILED, ats="unknown", extractor="none", error=str(exc)
        )
    return {"schema": ctx.step("store", lambda: services.store_schema(job.pk, ctx.payload["version"], read))}


@task("answerpacks.build", queue="llm", max_attempts=4, lease_seconds=180, priority=2)
def build(ctx):
    """Answer every field: factual ones from the profile (no model), written
    ones grounded and checked, sensitive ones left to the candidate."""
    pack = (
        AnswerPack.objects.select_related("candidate__user", "job__employer")
        .filter(pk=ctx.payload["pack_id"])
        .first()
    )
    if pack is None or pack.status in (AnswerPack.Status.READY, AnswerPack.Status.FAILED):
        return {"outcome": "nothing to do"}

    schema = services.ensure_schema(pack.job)
    if schema is None:
        services.set_status(pack.pk, AnswerPack.Status.READING_FORM)
        ctx.set_progress(stage="reading_form")
        raise Waiting(2, "reading the form")
    if schema.status != FormSchema.Status.READY:
        reason = schema.note or schema.error or "We couldn't read this form."
        return {
            "outcome": ctx.step(
                "failed", lambda: services.fail_pack(pack.pk, FAILURE_MESSAGES[schema.status], reason)
            )
        }

    try:
        ctx.step(
            "charge",
            lambda: billing.consume(
                pack.candidate, services.METER, services.charge_key(pack.candidate_id, pack.job_id)
            ),
        )
    except billing.QuotaExceeded:
        reason = "You've used this month's answer packs. Upgrade or wait for next month."
        return {"outcome": ctx.step("failed", lambda: services.fail_pack(pack.pk, "quota_exceeded", reason))}

    services.set_status(pack.pk, AnswerPack.Status.ANSWERING, schema.pk)
    fields = list(schema.fields.all())
    profile = fill.build_profile(pack.candidate, pack.job)
    factual, to_write = [], []
    for item in fields:
        answer = fill.answer(item, profile)
        if answer is None:
            to_write.append(item)
        else:
            factual.append({"field_id": item.pk, **answer})
    ctx.step("facts", lambda: services.store_answers(pack.pk, factual))
    ctx.set_progress(stage="answering", done=len(factual), total=len(fields))

    facts = services.writer_facts(pack.candidate)
    subject = f"candidate:{pack.candidate_id}"
    for index, item in enumerate(to_write, start=1):
        ctx.heartbeat()
        try:
            ctx.step(
                f"write:{item.pk}",
                lambda item=item: services.store_answers(
                    pack.pk, [{"field_id": item.pk, **write.write(item, facts, pack.job, subject=subject)}]
                ),
            )
        except (LlmPermanentError, LlmTransientError) as exc:
            if isinstance(exc, LlmTransientError) and not ctx.is_last_attempt:
                raise
            guidance = "We couldn't write this one. Answer it yourself."
            ctx.step(
                f"write:{item.pk}",
                lambda item=item, guidance=guidance: services.store_answers(
                    pack.pk, [{"field_id": item.pk, "kind": Answer.Kind.YOU_ANSWER, "guidance": guidance}]
                ),
            )
        ctx.set_progress(stage="answering", done=len(factual) + index, total=len(fields))
    ctx.step("finish", lambda: services.finish_pack(pack.pk))
    ctx.set_progress(stage="ready", done=len(fields), total=len(fields))
    return {"answers": len(fields), "written": len(to_write)}


@task("answerpacks.generate_document", queue="llm", max_attempts=4, lease_seconds=180, priority=3)
def generate_document(ctx):
    """A CV or cover letter: charge once, write the grounded parts (one paid
    step), then fit the page count and store the PDF and DOCX."""
    document = GeneratedDocument.objects.filter(pk=ctx.payload["document_id"]).first()
    if document is None or document.status != GeneratedDocument.Status.QUEUED:
        return {"outcome": "nothing to do"}
    key = services.document_key(
        document.candidate_id, document.job_id, document.country, document.kind, document.programme_id
    )
    try:
        ctx.step("charge", lambda: billing.consume(document.candidate, services.DOCUMENT_METER, key))
    except billing.QuotaExceeded:
        reason = "Your plan doesn't include more documents this month. Upgrade to make one."
        return {
            "outcome": ctx.step(
                "failed", lambda: services.fail_document(document.pk, "quota_exceeded", reason)
            )
        }

    ctx.set_progress(stage="writing")
    try:
        content = ctx.step("content", lambda: services.build_content(document.pk))
    except LlmPermanentError:
        content = None
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        content = None
    if content is None:
        reason = (
            "We couldn't write this right now. You haven't been charged."
            if document.kind != GeneratedDocument.Kind.CV
            else "We couldn't build this CV. You haven't been charged."
        )
        return {
            "outcome": ctx.step(
                "failed", lambda: services.fail_document(document.pk, "not_written", reason, refund=True)
            )
        }

    ctx.set_progress(stage="formatting")
    return {"status": ctx.step("render", lambda: services.render_document(document.pk, content))}


@task("answerpacks.rewrite", queue="llm", max_attempts=4, lease_seconds=120, priority=2)
def rewrite(ctx):
    """Regenerate: write one answer again. Free, but capped per answer
    (``Answer.MAX_REGENERATIONS``); the text it replaces is kept to compare."""
    answer = (
        Answer.objects.select_related("field", "pack__candidate", "pack__job__employer")
        .filter(pk=ctx.payload["answer_id"])
        .first()
    )
    if answer is None or answer.task_id is None:
        return {"outcome": "nothing to do"}
    pack = answer.pack
    facts = services.writer_facts(pack.candidate)
    try:
        # A step, so a retry after the write never pays for it twice.
        result = ctx.step(
            "write",
            lambda: write.write(answer.field, facts, pack.job, subject=f"candidate:{pack.candidate_id}"),
        )
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        result = None
    except LlmPermanentError:
        result = None
    return {"outcome": ctx.step("store", lambda: services.store_rewrite(answer.pk, result))}


@task("answerpacks.tighten_bullet", queue="llm", max_attempts=4, lease_seconds=90, priority=2)
def tighten_bullet(ctx):
    """Rewrite one CV bullet tighter, from itself alone (no facts beyond what
    it already says, so it can't grow a claim). Free, capped per bullet."""
    document = (
        GeneratedDocument.objects.select_related("candidate").filter(pk=ctx.payload["document_id"]).first()
    )
    if document is None:
        return {"outcome": "gone"}
    bullet = services.find_bullet(document.content, ctx.payload["bullet_id"])
    if bullet is None or not bullet.get("task_id"):
        return {"outcome": "nothing to do"}
    original = bullet.get("original") or bullet["text"]
    subject = f"candidate:{document.candidate_id}"

    def write_and_shape() -> dict | None:
        # A step's result is stored (so a retry never pays for it twice), so
        # it must be plain JSON, not the Grounded dataclass grounded() returns.
        grounded = write.grounded(
            "Rewrite this CV bullet point to be tighter and more specific, in the same voice, "
            "without adding anything it doesn't already say.",
            len(original),
            [{"id": "original", "text": original}],
            None,
            purpose="answerpacks.tighten_bullet",
            judge_purpose="answerpacks.tighten_bullet_check",
            subject=subject,
        )
        if grounded is None:
            return None
        return {"value": grounded.text, "flagged": grounded.flagged}

    try:
        result = ctx.step("write", write_and_shape)
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        result = None
    except LlmPermanentError:
        result = None
    return {
        "outcome": ctx.step(
            "store", lambda: services.store_tightened(document.pk, ctx.payload["bullet_id"], result)
        )
    }


@task("answerpacks.write_page", queue="llm", max_attempts=4, lease_seconds=180, priority=2)
def write_page(ctx):
    """Written answers for a page on a site we don't list (from the extension).
    Charged once per page, refunded if nothing could be written."""
    row = (
        PageAnswers.objects.select_related("candidate__user")
        .filter(pk=ctx.payload["page_answers_id"])
        .first()
    )
    if row is None or row.status != PageAnswers.Status.QUEUED:
        return {"outcome": "nothing to do"}

    try:
        ctx.step(
            "charge",
            lambda: billing.consume(
                row.candidate, services.METER, page.charge_key(row.candidate_id, row.page_key)
            ),
        )
    except billing.QuotaExceeded:
        reason = "You've used this month's answer packs. Upgrade or wait for next month."
        return {"outcome": ctx.step("failed", lambda: page.fail(row.pk, "quota_exceeded", reason))}

    facts = services.writer_facts(row.candidate)
    job = page.PageJob(title=row.page_title or "The role on this page", description_text=row.job_text)
    subject = f"candidate:{row.candidate_id}"
    answers: list[dict] = []
    for question in row.questions:
        ctx.heartbeat()
        item = FormField(
            key=question["key"],
            label=question["label"],
            field_type=FormField.Type.TEXTAREA,
            max_length=question.get("max_length"),
        )
        try:
            result = ctx.step(
                f"write:{question['key']}", lambda item=item: write.write(item, facts, job, subject=subject)
            )
        except (LlmPermanentError, LlmTransientError) as exc:
            if isinstance(exc, LlmTransientError) and not ctx.is_last_attempt:
                raise
            result = {
                "kind": Answer.Kind.YOU_ANSWER,
                "value": "",
                "source": "",
                "flagged": False,
                "guidance": "We couldn't write this one. Answer it yourself.",
            }
        answers.append(
            {
                "key": question["key"],
                "kind": result["kind"],
                "value": result.get("value", ""),
                "source": result.get("source", ""),
                "guidance": result.get("guidance", ""),
                "flagged": bool(result.get("flagged")),
            }
        )

    if not any(answer["kind"] == Answer.Kind.WRITTEN for answer in answers):
        reason = answers[0]["guidance"] if answers else "There were no questions to answer."
        return {
            "outcome": ctx.step("failed", lambda: page.fail(row.pk, "nothing_written", reason, refund=True))
        }
    return {"outcome": ctx.step("finish", lambda: page.finish(row.pk, answers))}
