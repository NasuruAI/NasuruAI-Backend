"""Task kinds for interview practice."""

from apps.billing import services as billing
from apps.core import llm
from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.taskq.registry import task

from . import services
from .models import Attempt, Kind, Session


@task("coaching.prepare", queue="llm", max_attempts=3, lease_seconds=120, priority=3)
def prepare(ctx):
    session = (
        Session.objects.select_related("candidate", "job__employer", "route")
        .filter(pk=ctx.payload["session_id"])
        .first()
    )
    if session is None or session.status != Session.Status.PREPARING:
        return {"outcome": "nothing to do"}
    try:
        ctx.step(
            "charge",
            lambda: billing.consume(session.candidate, services.METER, services.charge_key(session.pk)),
        )
    except billing.QuotaExceeded:
        reason = "Your plan doesn't include interview practice, or you've used this month's sessions."
        return {"outcome": ctx.step("failed", lambda: services.fail(session.pk, "quota_exceeded", reason))}

    if session.kind == Kind.JOB:
        if not llm.is_enabled():
            reason = "Question writing isn't available right now. You haven't been charged."
            return {
                "outcome": ctx.step(
                    "failed", lambda: services.fail(session.pk, "unavailable", reason, refund=True)
                )
            }
        try:
            questions = ctx.step("questions", lambda: services.questions_for_job(session.job))
        except (LlmPermanentError, LlmTransientError) as exc:
            if isinstance(exc, LlmTransientError) and not ctx.is_last_attempt:
                raise
            questions = []
        if not questions:
            reason = "We couldn't write questions for this job. You haven't been charged."
            return {
                "outcome": ctx.step(
                    "failed", lambda: services.fail(session.pk, "no_questions", reason, refund=True)
                )
            }
        return {"status": ctx.step("ready", lambda: services.ready(session.pk, questions))}

    question_set = services.question_set_for(session)
    if question_set is None:
        reason = "We don't have questions for this interview yet. You haven't been charged."
        return {
            "outcome": ctx.step(
                "failed", lambda: services.fail(session.pk, "no_questions", reason, refund=True)
            )
        }
    questions = question_set.questions[: services.QUESTIONS]
    return {"status": ctx.step("ready", lambda: services.ready(session.pk, questions, question_set.pk))}


@task("coaching.score", queue="llm", max_attempts=3, lease_seconds=90, priority=2)
def score(ctx):
    attempt = (
        Attempt.objects.select_related("session__candidate").filter(pk=ctx.payload["attempt_id"]).first()
    )
    if attempt is None or attempt.status != Attempt.Status.SCORING:
        return {"outcome": "nothing to do"}
    if not llm.is_enabled():
        Attempt.objects.filter(pk=attempt.pk).update(
            status=Attempt.Status.FAILED, feedback="Scoring isn't available right now."
        )
        return {"outcome": "failed"}
    try:
        result = ctx.step("score", lambda: services.score(attempt))
    except (LlmPermanentError, LlmTransientError) as exc:
        if isinstance(exc, LlmTransientError) and not ctx.is_last_attempt:
            raise
        Attempt.objects.filter(pk=attempt.pk).update(
            status=Attempt.Status.FAILED, feedback="We couldn't score this answer."
        )
        return {"outcome": "failed"}
    return {"status": ctx.step("store", lambda: services.store_score(attempt.pk, result))}
