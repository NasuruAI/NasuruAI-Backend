"""Task kinds for jobs and verification."""

from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.ingestion import http as ingest_http
from apps.taskq.registry import task

from . import offers, registry, scams, services
from .models import Job, OfferCheck


@task("jobs.process_postings", queue="ingest", max_attempts=5, lease_seconds=300, priority=5)
def process_postings(ctx):
    """Turn a poll's changed postings into jobs. Idempotent: re-running it
    finds the same rows by their unique keys."""
    return services.process_postings(ctx.payload["posting_ids"])


@task("jobs.verify", queue="ingest", max_attempts=5, lease_seconds=120, priority=6)
def verify(ctx):
    """Refresh the employer's registry status when due (network, outside any
    transaction), then run the checks and store the score."""
    job = Job.objects.select_related("employer").filter(pk=ctx.payload["job_id"]).first()
    if job is None:
        return {"outcome": "gone"}
    employer = job.employer
    if registry.enabled_for(job.country) and services.registry_due(employer):
        try:
            registration = registry.lookup(employer.name, job.country)
        except ingest_http.SourceFailed:
            if not ctx.is_last_attempt:
                raise
            registration = None  # verify anyway; the company check stays as it was
        if registration is not None:
            services.record_registration(employer.pk, registration)
    return services.store_checks(job.pk)


@task("jobs.check_offer", queue="interactive", max_attempts=3, lease_seconds=90, priority=1)
def check_offer(ctx):
    """Read an offer, run the checks and store the verdict (US-203, about 10 s).

    The model's reading is its own step, so a retry never pays for it twice.
    Without a model (no key configured) pasted text is still checked by the
    plain rules; an uploaded file can't be, and says so.
    """
    check = OfferCheck.objects.filter(pk=ctx.payload["offer_check_id"]).first()
    if check is None:
        return {"outcome": "deleted"}
    ctx.set_progress(stage="reading")
    try:
        model = ctx.step("read", lambda: offers.read_with_model(check))
    except LlmPermanentError:
        model = None
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        model = None
    if model is None and not check.text:
        reason = "We couldn't read this file. Paste the text of the offer instead."
        return {"outcome": ctx.step("failed", lambda: scams.fail_offer_check(check.pk, reason))}

    facts = offers.merge(model, offers.rule_signals(check.text))
    ctx.set_progress(stage="checking")
    results, verdict = offers.run(facts)
    ctx.set_progress(stage="done", verdict=verdict)
    return {
        "verdict": ctx.step("store", lambda: scams.complete_offer_check(check.pk, facts, results, verdict))
    }
