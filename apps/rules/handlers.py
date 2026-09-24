"""Task kinds for eligibility."""

from django.db import transaction

from apps.candidates.models import Candidate
from apps.taskq.registry import task

from . import engine, services

BATCH = 1000


@task("rules.recompute_candidate", queue="interactive", max_attempts=5, priority=2)
def recompute_candidate(ctx):
    candidate = Candidate.objects.filter(pk=ctx.payload["candidate_id"]).first()
    if candidate is None:
        return {"outcome": "deleted"}
    results = engine.compute_for_candidate(candidate)
    return {"routes": len(results)}


@task("rules.recompute_all", queue="maintenance", max_attempts=3, lease_seconds=600)
def recompute_all(ctx):
    """Fan out a coalesced recompute per candidate, at low priority, in
    batches, so a rule publish never starves interactive work (§4.1)."""
    queued = 0
    ids = list(Candidate.objects.values_list("pk", flat=True))
    for start in range(0, len(ids), BATCH):
        with transaction.atomic():
            for candidate_id in ids[start : start + BATCH]:
                services.enqueue_recompute(candidate_id, priority=7, delay=0)
                queued += 1
        ctx.heartbeat()
    return {"queued": queued}
