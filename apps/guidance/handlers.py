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
