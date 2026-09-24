"""Eligibility: rules decide, deterministically (principles H1).

Two halves:

* :func:`evaluate_route` is pure: context + rule versions + gates in, status +
  gaps + trace out. Same inputs, same answer, every time (golden-file tested).
* :func:`compute_for_candidate` gathers inputs and writes results with the
  stale-write guard from docs/nasuru-ai/job-queue.md §4.2: a result computed
  from older profile or rule versions never overwrites a newer one.

Status, in order of precedence:

1. **blocked** — a nationality gate closes the route (checked before any rule).
2. **not_eligible** — a requirement fails that the candidate can't act on.
3. **eligible_if** — a requirement fails or is unknown but can be met, or a
   requirement passed only on a rule that is past its re-check date (M1-12).
4. **eligible** — every requirement passes on fresh rules.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.candidates.models import Candidate

from . import context as context_builder
from .logic import UNKNOWN, LogicError, evaluate, truth
from .models import EligibilityChange, EligibilityResult, NationalityGate, Route, RulesetVersion, RuleVersion

logger = logging.getLogger(__name__)

Status = EligibilityResult.Status
STALE_GAP = "One of these requirements is awaiting re-verification by our researchers."
NO_RULES_GAP = "We haven't finished checking this route's requirements yet."


@dataclass
class RouteResult:
    status: str
    gaps: list[dict] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    trace: list[dict] = field(default_factory=list)
    uses_stale_rules: bool = False


def _provenance(item) -> dict:
    return {
        "source_name": item.source.name,
        "source_url": item.source.url,
        "verified_at": item.verified_at.isoformat(),
        "is_stale": item.is_stale,
    }


def _outcome(value) -> str:
    result = truth(value)
    if result is UNKNOWN:
        return "unknown"
    return "pass" if result else "fail"


def evaluate_route(context: dict, rules: list[RuleVersion], gates: list[NationalityGate]) -> RouteResult:
    trace: list[dict] = []

    held = set(
        context.get("nationalities") or ([context["nationality"]] if context.get("nationality") else [])
    )
    for gate in gates:
        if gate.nationality in held:
            trace.append(
                {"gate": gate.nationality, "effect": gate.effect, "note": gate.note, **_provenance(gate)}
            )
            # A second nationality that isn't gated keeps the route open.
            ungated = held - {g.nationality for g in gates if g.effect == NationalityGate.Effect.BLOCKED}
            if gate.effect == NationalityGate.Effect.BLOCKED and not ungated:
                return RouteResult(status=Status.BLOCKED, reasons=[gate.note], trace=trace)

    if not rules:
        return RouteResult(
            status=Status.ELIGIBLE_IF, gaps=[{"key": "rules_pending", "text": NO_RULES_GAP}], trace=trace
        )

    groups: dict[str, list[tuple[RuleVersion, str]]] = {}
    for rule in rules:
        try:
            evaluation = evaluate(rule.logic, context, rule.value)
            outcome = _outcome(evaluation.value)
            reads = evaluation.reads
        except LogicError:
            logger.exception("Rule %s failed to evaluate; treating it as unknown", rule.pk)
            outcome, reads = "unknown", {}
        groups.setdefault(rule.group or rule.key, []).append((rule, outcome))
        trace.append(
            {
                "key": rule.key,
                "group": rule.group,
                "description": rule.description,
                "outcome": outcome,
                "inputs": reads,
                "value": rule.value,
                "unit": rule.unit,
                "version_id": str(rule.pk),
                **_provenance(rule),
            }
        )

    gaps: list[dict] = []
    reasons: list[str] = []
    blocking = uses_stale = False
    for group_key, members in groups.items():
        outcomes = [outcome for _, outcome in members]
        if "pass" in outcomes:
            passing = [rule for rule, outcome in members if outcome == "pass"]
            if all(rule.is_stale for rule in passing):
                uses_stale = True
            reasons.append(passing[0].description)
            continue
        open_members = [rule for rule, outcome in members if outcome != "pass"]
        closable = any(rule.closable for rule in open_members)
        failed = all(outcome == "fail" for outcome in outcomes)
        if failed and not closable:
            blocking = True
            reasons.append(open_members[0].description)
            continue
        gaps.append(
            {
                "key": group_key,
                "text": open_members[0].gap_message(),
                "alternatives": [rule.gap_message() for rule in open_members[1:]],
                "unknown": not failed,
            }
        )

    if blocking:
        return RouteResult(Status.NOT_ELIGIBLE, gaps, reasons, trace, uses_stale)
    if gaps:
        return RouteResult(Status.ELIGIBLE_IF, gaps, reasons, trace, uses_stale)
    if uses_stale:
        return RouteResult(
            Status.ELIGIBLE_IF,
            [{"key": "stale", "text": STALE_GAP, "alternatives": [], "unknown": True}],
            reasons,
            trace,
            True,
        )
    return RouteResult(Status.ELIGIBLE, [], reasons, trace, False)


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


def current_ruleset_version() -> int:
    row, _ = RulesetVersion.objects.get_or_create(id=1)
    return row.version


def rules_in_force(route_ids, on: date) -> dict:
    rules = (
        RuleVersion.objects.select_related("source")
        .filter(route_id__in=route_ids, status=RuleVersion.Status.PUBLISHED, effective_from__lte=on)
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=on))
        .order_by("key")
    )
    by_route: dict = {}
    for rule in rules:
        by_route.setdefault(rule.route_id, []).append(rule)
    return by_route


def gates_in_force(route_ids, on: date) -> dict:
    gates = (
        NationalityGate.objects.select_related("source")
        .filter(route_id__in=route_ids, effective_from__lte=on)
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=on))
    )
    by_route: dict = {}
    for gate in gates:
        by_route.setdefault(gate.route_id, []).append(gate)
    return by_route


# ---------------------------------------------------------------------------
# Computing and writing
# ---------------------------------------------------------------------------


def compute_for_candidate(
    candidate: Candidate, *, today: date | None = None, route_filter=None
) -> list[EligibilityResult]:
    """Evaluate every active route (all seven countries: compare mode needs
    them) and store the results. Versions are read *before* inputs, so a
    result can only ever be labelled older than the data it used — never
    newer — and the guard stays safe."""
    today = today or timezone.localdate()
    ruleset_version = current_ruleset_version()
    profile = candidate_services.confirmed_profile(candidate)
    profile_version = profile["profile_version"]
    context = context_builder.build(profile, today=today)

    routes = list(Route.objects.filter(is_active=True))
    if route_filter is not None:
        routes = [route for route in routes if route_filter(route)]
    route_ids = [route.pk for route in routes]
    rules = rules_in_force(route_ids, today)
    gates = gates_in_force(route_ids, today)

    stored = []
    for route in routes:
        result = evaluate_route(context, rules.get(route.pk, []), gates.get(route.pk, []))
        stored.append(_write(candidate, route, result, profile_version, ruleset_version))
    return stored


def _write(
    candidate, route, result: RouteResult, profile_version: int, ruleset_version: int
) -> EligibilityResult:
    now = timezone.now()
    fields = {
        "status": result.status,
        "gaps": result.gaps,
        "reasons": result.reasons,
        "trace": result.trace,
        "uses_stale_rules": result.uses_stale_rules,
        "profile_version": profile_version,
        "ruleset_version": ruleset_version,
        "computed_at": now,
    }
    for _ in range(2):
        try:
            with transaction.atomic():
                existing = (
                    EligibilityResult.objects.select_for_update()
                    .filter(candidate=candidate, route=route)
                    .first()
                )
                if existing is None:
                    return EligibilityResult.objects.create(candidate=candidate, route=route, **fields)
                if existing.profile_version > profile_version or existing.ruleset_version > ruleset_version:
                    return existing  # a newer computation already landed; never overwrite it
                previous, previous_ruleset = existing.status, existing.ruleset_version
                for name, value in fields.items():
                    setattr(existing, name, value)
                existing.save()
                if previous != result.status:
                    EligibilityChange.objects.get_or_create(
                        candidate=candidate,
                        route=route,
                        profile_version=profile_version,
                        ruleset_version=ruleset_version,
                        defaults={
                            "from_status": previous,
                            "to_status": result.status,
                            "cause": "rules" if ruleset_version > previous_ruleset else "profile",
                        },
                    )
                return existing
        except IntegrityError:
            continue  # two first computations raced to insert; the loop re-reads
    raise RuntimeError("Could not store eligibility result")  # pragma: no cover


def results_are_current(candidate: Candidate, today: date | None = None) -> bool:
    today = today or timezone.localdate()
    candidate.refresh_from_db(fields=["profile_version"])
    active_routes = Route.objects.filter(is_active=True).count()
    results = candidate.eligibility.filter(
        profile_version=candidate.profile_version,
        ruleset_version=current_ruleset_version(),
        computed_at__date=today,
    ).count()
    return results == active_routes
