"""Changing the rules safely (user story US-601; ui/staff-console.md §4).

draft → submit → approve (a different researcher) → published on its date.

* **Four eyes.** The drafter can never approve their own change.
* **No lost updates.** A draft records the published version it replaces
  (``based_on``). If someone else published in the meantime, approval refuses
  with "rebase required" instead of silently discarding their change.
* **No overlaps.** Publishing closes the previous version at the new
  version's start date; an exclusion constraint makes overlap impossible even
  if this code were bypassed.
* **Every result follows.** Publishing bumps the ruleset version and queues a
  coalesced recompute for every candidate — now, and again on the effective
  date if the change is dated in the future.
"""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, time

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.core import audit
from apps.taskq import api as taskq

from . import engine
from . import logic as rule_logic
from .models import Route, RulesetVersion, RuleVersion


class RuleWorkflowError(Exception):
    code = "rule_workflow_error"


class FourEyesRequired(RuleWorkflowError):
    code = "four_eyes_required"


class RebaseRequired(RuleWorkflowError):
    code = "rebase_required"


class InvalidTransition(RuleWorkflowError):
    code = "invalid_transition"


def current_published(route: Route, key: str) -> RuleVersion | None:
    return (
        RuleVersion.objects.filter(
            route=route, key=key, status=RuleVersion.Status.PUBLISHED, effective_to__isnull=True
        )
        .order_by("-effective_from")
        .first()
    )


def create_draft(*, route: Route, key: str, user, **fields) -> RuleVersion:
    rule_logic.validate(fields.get("logic"))
    draft = RuleVersion(
        route=route,
        key=key,
        drafted_by=user,
        based_on=current_published(route, key),
        status=RuleVersion.Status.DRAFT,
        effective_from=fields.pop("effective_from", None) or timezone.localdate(),
        **fields,
    )
    draft.save()
    return draft


def update_draft(draft: RuleVersion, **fields) -> RuleVersion:
    if draft.status not in (RuleVersion.Status.DRAFT, RuleVersion.Status.REJECTED):
        raise InvalidTransition("Only drafts can be edited; published versions never change.")
    if "logic" in fields:
        rule_logic.validate(fields["logic"])
    for name, value in fields.items():
        setattr(draft, name, value)
    draft.status = RuleVersion.Status.DRAFT
    draft.save()
    return draft


def submit(draft_id, user) -> RuleVersion:
    now = timezone.now()
    updated = RuleVersion.objects.filter(
        pk=draft_id, status__in=[RuleVersion.Status.DRAFT, RuleVersion.Status.REJECTED]
    ).update(status=RuleVersion.Status.IN_REVIEW, submitted_at=now, updated_at=now)
    if not updated:
        raise InvalidTransition("Only a draft can be submitted for review.")
    return RuleVersion.objects.get(pk=draft_id)


def reject(draft_id, reviewer, note: str) -> RuleVersion:
    if not (note or "").strip():
        raise ValueError("Say what needs changing.")
    now = timezone.now()
    updated = RuleVersion.objects.filter(pk=draft_id, status=RuleVersion.Status.IN_REVIEW).update(
        status=RuleVersion.Status.REJECTED, review_note=note.strip(), updated_at=now
    )
    if not updated:
        raise InvalidTransition("Only a version awaiting review can be sent back.")
    return RuleVersion.objects.get(pk=draft_id)


def approve(draft_id, approver, note: str = "", effective_from: date | None = None) -> RuleVersion:
    with transaction.atomic():
        draft = RuleVersion.objects.select_for_update().select_related("route", "source").get(pk=draft_id)
        if draft.status != RuleVersion.Status.IN_REVIEW:
            raise InvalidTransition("Only a version awaiting review can be approved.")
        if draft.drafted_by_id == approver.pk:
            raise FourEyesRequired("A second researcher must approve this change.")

        # Lock the rule's current version so two approvals of competing drafts serialise.
        current = (
            RuleVersion.objects.select_for_update()
            .filter(
                route=draft.route,
                key=draft.key,
                status=RuleVersion.Status.PUBLISHED,
                effective_to__isnull=True,
            )
            .first()
        )
        if (current.pk if current else None) != draft.based_on_id:
            raise RebaseRequired(
                "Another version was published since this draft began. Start from the current one."
            )

        start = effective_from or draft.effective_from
        if current is not None:
            if start <= current.effective_from:
                raise InvalidTransition(f"The new version must start after {current.effective_from}.")
            current.effective_to = start
            current.save(update_fields=["effective_to", "updated_at"])

        now = timezone.now()
        draft.effective_from = start
        draft.status = RuleVersion.Status.PUBLISHED
        draft.approved_by = approver
        draft.approved_at = now
        draft.review_note = note.strip()
        draft.mark_verified(now)  # approval is a person verifying against the source
        draft.save()

        RulesetVersion.objects.get_or_create(id=1)
        RulesetVersion.objects.filter(id=1).update(version=F("version") + 1)

        audit.record(
            "publish",
            target=draft,
            actor=approver,
            target_label=f"Rule {draft.route.code}.{draft.key}",
            metadata={
                "value": draft.value,
                "effective_from": start.isoformat(),
                "replaces": str(current.pk) if current else None,
            },
        )
        schedule_recompute_all()
        if start > timezone.localdate():
            schedule_recompute_all(run_at=timezone.make_aware(datetime.combine(start, time(0, 5))))
    return draft


def schedule_recompute_all(run_at=None):
    return taskq.enqueue("rules.recompute_all", {}, run_at=run_at)


def enqueue_recompute(candidate_id, *, priority: int = 2, delay: float = 3):
    """Coalesced: a burst of changes becomes one recompute (job-queue.md §4.1)."""
    return taskq.enqueue(
        "rules.recompute_candidate",
        {"candidate_id": str(candidate_id)},
        coalesce_key=f"rules.recompute:{candidate_id}",
        delay=delay,
        priority=priority,
        subject=f"candidate:{candidate_id}",
    )


def preview_impact(draft: RuleVersion, limit: int = 5000) -> dict:
    """How many candidates would change status if ``draft`` were in force now.

    Evaluates in memory with the draft substituted for its current version;
    writes nothing.
    """
    from apps.candidates import services as candidate_services
    from apps.candidates.models import Candidate

    from . import context as context_builder

    today = timezone.localdate()
    rules = engine.rules_in_force([draft.route_id], today).get(draft.route_id, [])
    replaced = [rule for rule in rules if rule.key != draft.key] + [draft]
    gates = engine.gates_in_force([draft.route_id], today).get(draft.route_id, [])

    transitions: Counter = Counter()
    checked = 0
    for candidate in Candidate.objects.all()[:limit]:
        context = context_builder.build(candidate_services.confirmed_profile(candidate), today=today)
        before = engine.evaluate_route(context, rules, gates).status
        after = engine.evaluate_route(context, replaced, gates).status
        checked += 1
        if before != after:
            transitions[f"{before}→{after}"] += 1
    return {"candidates_checked": checked, "changes": dict(transitions)}
