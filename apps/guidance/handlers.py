"""Task kinds for guidance."""

from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.taskq.registry import task

from . import ask, services
from .models import GuideAnswer


@task("guidance.answer", queue="llm", max_attempts=3, lease_seconds=120, priority=2)
def answer(ctx):
    """Answer from the official pages, verify every quote, store. The model's
    reading is one step, so a retry never pays twice."""
    row = GuideAnswer.objects.select_related("route").filter(pk=ctx.payload["answer_id"]).first()
    if row is None or row.status != GuideAnswer.Status.ANSWERING:
        return {"outcome": "nothing to do"}
    sources = ask.sources_for(row.route)
    try:
        result = ctx.step("answer", lambda: ask.answer(row.route, row.question, sources))
    except LlmPermanentError:
        result = None
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        result = None
    if result is None:
        GuideAnswer.objects.filter(pk=row.pk).update(status=GuideAnswer.Status.FAILED)
        return {"outcome": "failed"}
    return {"status": ctx.step("store", lambda: services.store_answer(row.pk, result))}


@task("guidance.help_reply", queue="llm", max_attempts=3, lease_seconds=180, priority=1)
def help_reply(ctx):
    """Triage, read the verified pages, answer with checked quotes, store."""
    from apps.candidates import services as candidate_services

    from . import help
    from .models import HelpMessage

    row = (
        HelpMessage.objects.select_related("conversation__user").filter(pk=ctx.payload["message_id"]).first()
    )
    if row is None or row.kind != HelpMessage.Kind.ANSWERING:
        return {"outcome": "nothing to do"}
    question, history = services.help_history(row)
    candidate = getattr(row.conversation.user, "candidate", None)
    active = candidate_services.active_destination(candidate) if candidate else None
    try:
        result = ctx.step(
            "reply",
            lambda: help.reply(
                question, history, page_route=row.route, destination=active.country if active else ""
            ),
        )
    except LlmPermanentError:
        result = None
    except LlmTransientError:
        if not ctx.is_last_attempt:
            raise
        result = None
    if result is None:
        result = {"kind": HelpMessage.Kind.FAILED, "text": help.FAILED, "citations": []}
    return {"kind": ctx.step("store", lambda: services.store_help_reply(row.pk, result))}
