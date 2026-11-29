"""Task kinds for the candidate profile."""

from apps.core.llm import LlmPermanentError, LlmTransientError, LlmUnavailable
from apps.taskq.registry import task

from . import extraction, services
from .extraction import UnreadableDocument
from .models import CandidateDocument, DocumentAccess


@task("candidates.extract_document", queue="llm", max_attempts=4, lease_seconds=180, priority=2)
def extract_document(ctx):
    """Read one document into unconfirmed facts.

    The model call is its own step, so its (paid-for) output is stored before
    it is used: a retry after a crash reads the stored extraction instead of
    calling the model again.
    """
    document = CandidateDocument.objects.filter(pk=ctx.payload["document_id"]).first()
    if document is None:
        return {"outcome": "deleted"}

    ctx.set_progress(stage="reading")
    try:
        # Read (and log the read) outside the step: the file was opened even
        # if the model then fails, and the access log must say so.
        content = None
        if not ctx.done("extract"):
            content = services.read_document(
                document.candidate, document, action=DocumentAccess.Action.EXTRACT
            )
        extracted = ctx.step(
            "extract", lambda: extraction.extract(document, content or b"").model_dump(mode="json")
        )
    except UnreadableDocument:
        reason = (
            "We couldn't find any text to read in this file — it may be a scan or a photo. "
            "You can add the details yourself in a later step."
        )
        ctx.step("failed", lambda: services.mark_extraction_failed(document.pk, reason))
        return {"outcome": "no_text"}
    except LlmUnavailable:
        # No model configured (e.g. a missing gateway key). Retrying will not help
        # until that is fixed, and we must not leave the document stuck in
        # "extracting" forever, so mark it failed cleanly here.
        reason = "Reading documents isn't available right now. Please try again later."
        ctx.step("failed", lambda: services.mark_extraction_failed(document.pk, reason))
        return {"outcome": "unavailable"}
    except LlmPermanentError as exc:
        reason = f"We couldn't read this document ({exc.code})."
        ctx.step("failed", lambda: services.mark_extraction_failed(document.pk, reason))
        return {"outcome": "failed"}
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        reason = "We couldn't read this document right now. Try uploading it again later."
        ctx.step("failed", lambda: services.mark_extraction_failed(document.pk, reason))
        return {"outcome": "failed"}

    ctx.set_progress(stage="saving")
    created = ctx.step("facts", lambda: services.create_facts_from_extraction(document.pk, extracted))
    ctx.set_progress(stage="done", facts=created)
    return {"outcome": "extracted", "facts": created}


@task("candidates.check_funds", queue="llm", max_attempts=4, lease_seconds=300, priority=3)
def check_funds(ctx):
    """Read each statement (one paid step each, reused on retry), then do the
    arithmetic against the route's rule."""
    from . import funds
    from .models import FundsCheck

    check = FundsCheck.objects.select_related("candidate").filter(pk=ctx.payload["check_id"]).first()
    if check is None or check.status != FundsCheck.Status.CHECKING:
        return {"outcome": "nothing to do"}
    from apps.core import llm

    if not llm.is_enabled():
        reason = "Reading statements isn't available right now. Try again later."
        return {"outcome": ctx.step("failed", lambda: services.fail_funds_check(check.pk, reason))}
    statements = []
    for document in check.documents.all():
        ctx.heartbeat()
        step = f"read:{document.pk}"
        content = None
        if not ctx.done(step):
            content = services.read_document(check.candidate, document, action=DocumentAccess.Action.CHECK)
        try:
            statements.append(
                ctx.step(step, lambda d=document, c=content: funds.read_statement(d, check.candidate, c))
            )
        except LlmPermanentError:
            reason = (
                f"We couldn't read {document.original_filename}. Upload a clearer copy or the bank's PDF."
            )
            return {"outcome": ctx.step("failed", lambda r=reason: services.fail_funds_check(check.pk, r))}
    return {"verdict": ctx.step("analyse", lambda: services.finish_funds_check(check.pk, statements))}


@task("candidates.export", queue="maintenance", max_attempts=3, lease_seconds=600, priority=6)
def export_data(ctx):
    from . import data_rights

    return {"status": ctx.step("build", lambda: data_rights.finish_export(ctx.payload["export_id"]))}


@task("candidates.erase", queue="maintenance", max_attempts=5, lease_seconds=600, priority=4)
def erase_data(ctx):
    """The key was shredded in the request; this removes the files and rows."""
    from . import data_rights

    return data_rights.erase(ctx.payload["candidate_id"], ctx.payload["record_id"])
