"""Building, ranking and following pathways.

Ranking (PRD M1-11), in order:

1. **Probability band** from the first step's eligibility: high (eligible),
   medium (eligible if one or two gaps close), low (more gaps). Routes that are
   blocked or not eligible never appear.
2. **Leads to permanent residence** before routes that don't.
3. **Known total cost**, cheapest first; unknown costs sort last and say so.
4. **Months to arrival**, soonest first.

The band is deliberately coarse. We never show a percentage we can't back
with published outcome data (principles A2, A7).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.rules import engine
from apps.rules.models import EligibilityResult, Route
from apps.sources import fx

from .models import CandidatePlan, RouteCost, ShareLink, Todo

Status = EligibilityResult.Status
BAND_WEIGHT = {"high": 3, "medium": 2, "low": 1}
MAX_SHOWN = 3


class PlanError(Exception):
    code = "plan_error"


class InvalidPathway(PlanError):
    code = "invalid_pathway"


class NoDestination(PlanError):
    code = "no_destination"


class TodoConflict(PlanError):
    code = "version_conflict"

    def __init__(self, todo: Todo):
        super().__init__("This changed on another device.")
        self.todo = todo


class InvalidEvidence(PlanError):
    code = "invalid_evidence"


@dataclass
class Step:
    code: str
    name: str
    country: str
    family: str
    status: str
    gaps: list[dict]
    months: int | None
    leads_to_pr: bool


@dataclass
class Pathway:
    steps: list[Step]
    band: str
    leads_to_pr: bool
    months_to_arrival: int | None
    cost: dict = field(default_factory=dict)

    @property
    def codes(self) -> list[str]:
        return [step.code for step in self.steps]

    @property
    def title(self) -> str:
        return " → ".join(step.name for step in self.steps)

    def as_dict(self) -> dict:
        data = asdict(self)
        data["codes"] = self.codes
        data["title"] = self.title
        return data


def band_for(result: EligibilityResult) -> str | None:
    if result.status == Status.ELIGIBLE:
        return "high"
    if result.status == Status.ELIGIBLE_IF:
        return "medium" if len(result.gaps) <= 2 else "low"
    return None


def _step(result: EligibilityResult) -> Step:
    route = result.route
    return Step(
        code=route.code,
        name=route.name,
        country=route.country,
        family=route.family,
        status=result.status,
        gaps=result.gaps,
        months=route.typical_months_to_arrival,
        leads_to_pr=route.leads_to_pr,
    )


# ---------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------


def pathway_cost(route_ids: list) -> dict:
    """Everything a pathway costs, in naira, with every line's source.

    Proof of funds is shown separately: it must sit in an account, it isn't
    spent (design-system.md CostBreakdown). Costs we can't convert, and routes
    nobody has costed yet, are reported as such rather than silently omitted.
    """
    items, missing_routes, unconverted = [], [], []
    spend = proof = Decimal(0)
    costs = RouteCost.objects.select_related("source", "route").filter(route_id__in=route_ids, optional=False)
    costed = set()
    for cost in costs:
        costed.add(cost.route_id)
        amount = cost.amount * (cost.quantity if cost.per != RouteCost.Per.ONCE else 1)
        line = {
            "route": cost.route.code,
            "category": cost.category,
            "label": cost.label,
            "amount": str(amount),
            "currency": cost.currency,
            "ngn": None,
            **{k: v for k, v in cost.provenance().items() if k != "verified_at"},
            "verified_at": cost.verified_at.isoformat(),
        }
        try:
            ngn = amount if cost.currency == "NGN" else fx.convert(amount, cost.currency).converted
            line["ngn"] = str(ngn)
            if cost.category == RouteCost.Category.PROOF_OF_FUNDS:
                proof += ngn
            else:
                spend += ngn
        except fx.NoRate:
            unconverted.append(cost.currency)
        items.append(line)
    for route in Route.objects.filter(pk__in=route_ids).exclude(pk__in=costed):
        missing_routes.append(route.code)
    return {
        "spend_ngn": str(spend),
        "proof_of_funds_ngn": str(proof),
        "items": items,
        "routes_not_costed": missing_routes,
        "currencies_without_rate": sorted(set(unconverted)),
        "complete": not missing_routes and not unconverted,
    }


# ---------------------------------------------------------------------------
# Building and ranking
# ---------------------------------------------------------------------------


def current_results(candidate) -> dict[str, EligibilityResult]:
    if not engine.results_are_current(candidate):
        engine.compute_for_candidate(candidate)
    return {
        r.route.code: r for r in candidate.eligibility.select_related("route").filter(route__is_active=True)
    }


def build_pathways(candidate, country: str | None = None) -> list[Pathway]:
    if country is None:
        active = candidate_services.active_destination(candidate)
        if active is None:
            raise NoDestination("Choose a destination first.")
        country = active.country
    results = current_results(candidate)
    routes = {
        route.code: route for route in Route.objects.filter(is_active=True).prefetch_related("leads_to")
    }

    pathways: list[Pathway] = []
    for code, result in results.items():
        if result.route.country != country:
            continue
        band = band_for(result)
        if band is None:
            continue
        # A post-study route starts in-country, after study. It is only a
        # first step for someone already eligible; otherwise it appears as
        # the second step after a study route.
        if result.route.family == Route.Family.POST_STUDY and result.status != Status.ELIGIBLE:
            continue
        first = _step(result)
        pathways.append(
            Pathway([first], band, first.leads_to_pr, first.months, pathway_cost([result.route_id]))
        )
        for nxt in routes[code].leads_to.all():
            follow = results.get(nxt.code)
            if follow is None or follow.status == Status.BLOCKED:
                continue
            second = _step(follow)
            pathways.append(
                Pathway(
                    [first, second],
                    band,
                    first.leads_to_pr or second.leads_to_pr,
                    first.months,
                    pathway_cost([result.route_id, follow.route_id]),
                )
            )

    def sort_key(pathway: Pathway):
        spend = Decimal(pathway.cost["spend_ngn"]) if pathway.cost.get("complete") else None
        return (
            -BAND_WEIGHT[pathway.band],
            not pathway.leads_to_pr,
            spend is None,
            spend or 0,
            pathway.months_to_arrival if pathway.months_to_arrival is not None else 999,
            len(pathway.steps),
            pathway.title,
        )

    return sorted(pathways, key=sort_key)


# ---------------------------------------------------------------------------
# Choosing and following a plan
# ---------------------------------------------------------------------------


def choose(candidate, codes: list[str]) -> CandidatePlan:
    options = {tuple(p.codes): p for p in build_pathways(candidate)}
    pathway = options.get(tuple(codes))
    if pathway is None:
        raise InvalidPathway("That pathway isn't open to you in your destination right now.")
    now = timezone.now()
    with transaction.atomic():
        plan, created = CandidatePlan.objects.select_for_update().get_or_create(
            candidate=candidate,
            defaults={"steps": codes, "country": pathway.steps[0].country, "chosen_at": now},
        )
        if not created:
            plan.steps, plan.country, plan.chosen_at = codes, pathway.steps[0].country, now
            plan.version = F("version") + 1
            plan.save()
            plan.refresh_from_db()
        sync_todos(candidate, pathway)
    return plan


def plan_pathway(candidate) -> Pathway | None:
    """The chosen plan, re-read against today's eligibility. ``None`` if the
    chosen routes no longer form an open pathway (the candidate re-plans)."""
    plan = CandidatePlan.objects.filter(candidate=candidate).first()
    if plan is None:
        return None
    for pathway in build_pathways(candidate, plan.country):
        if pathway.codes == plan.steps:
            return pathway
    return None


#: Keys of to-dos the candidate added themselves (a gap from a route outside
#: the plan, a points what-if). The plan's sync never resolves them.
ADDED_PREFIX = "added:"


def add_todo(candidate, *, key: str, title: str, detail: str = "", route_code: str = "") -> tuple[Todo, bool]:
    """Add a to-do the candidate chose. ``(todo, created)``: adding the same key
    again returns the existing one, so a double tap adds it once."""
    route_id = None
    if route_code:
        route_id = Route.objects.filter(code=route_code, is_active=True).values_list("pk", flat=True).first()
        if route_id is None:
            raise InvalidPathway("That route doesn't exist.")
    full_key = f"{ADDED_PREFIX}{key}"
    try:
        with transaction.atomic():
            todo = Todo.objects.create(
                candidate=candidate,
                key=full_key,
                title=title.strip()[:300],
                detail=detail.strip(),
                route_id=route_id,
                sort_order=900,  # after the plan's own steps
            )
    except IntegrityError:
        return Todo.objects.get(candidate=candidate, key=full_key), False
    return todo, True


def sync_todos(candidate, pathway: Pathway) -> None:
    """Make the to-do list match the plan's current gaps.

    New gaps become to-dos; to-dos whose gap has closed are marked resolved
    (never deleted: the candidate sees what they achieved); gaps that reopen
    reopen their to-do. The stale-rule gap is ours to fix, not theirs.
    """
    wanted: dict[str, tuple[str, str, int, Any, bool]] = {}
    route_ids = dict(Route.objects.filter(code__in=pathway.codes).values_list("code", "pk"))
    order = 0
    for step in pathway.steps:
        for gap in step.gaps:
            if gap.get("key") in ("stale", "rules_pending"):
                continue
            order += 1
            detail = " Or: ".join(gap.get("alternatives") or [])
            wanted[f"{step.code}:{gap['key']}"] = (
                gap["text"],
                detail,
                order,
                route_ids.get(step.code),
                bool(gap.get("unknown")),
            )

    now = timezone.now()
    existing = {todo.key: todo for todo in candidate.todos.select_for_update()}
    for key, (title, detail, order, route_id, unknown) in wanted.items():
        todo = existing.get(key)
        if todo is None:
            try:
                with transaction.atomic():
                    Todo.objects.create(
                        candidate=candidate,
                        key=key,
                        title=title,
                        detail=detail,
                        route_id=route_id,
                        sort_order=order,
                        is_unknown=unknown,
                    )
            except IntegrityError:
                pass  # created concurrently; the next sync reconciles it
        else:
            changes = {"title": title, "detail": detail, "sort_order": order, "is_unknown": unknown}
            if todo.status == Todo.Status.RESOLVED:
                changes["status"] = Todo.Status.OPEN
            Todo.objects.filter(pk=todo.pk).update(version=F("version") + 1, updated_at=now, **changes)
    Todo.objects.filter(candidate=candidate, status=Todo.Status.OPEN).exclude(key__in=wanted).exclude(
        key__startswith=ADDED_PREFIX
    ).update(status=Todo.Status.RESOLVED, version=F("version") + 1, updated_at=now)


def set_todo(
    candidate,
    todo_id,
    expected_version: int,
    done: bool,
    *,
    confirmed_via: str = "",
    evidence_document_id=None,
    evidence_note: str = "",
) -> Todo:
    """Mark a to-do done (with proof) or re-open it.

    Self-service, so "done" is never a bare tick: it carries *how* it was
    confirmed — a vault ``document`` (validated to belong to the candidate) or an
    explicit ``self`` attestation — plus an optional note and the ``done_at``
    stamp the UI shows as "confirmed on …". Re-opening clears all of it. A gap the
    engine can close from the profile never comes through here; it becomes
    RESOLVED in ``sync_todos`` instead.
    """
    now = timezone.now()
    if done:
        if confirmed_via not in Todo.ConfirmedVia.values:
            raise InvalidEvidence("Say how this is confirmed: a document or your own confirmation.")
        if confirmed_via == Todo.ConfirmedVia.DOCUMENT:
            from apps.candidates.models import CandidateDocument

            owned = CandidateDocument.objects.filter(pk=evidence_document_id, candidate=candidate).exists()
            if not owned:
                raise InvalidEvidence("Attach one of your own documents as evidence.")
        else:
            evidence_document_id = None  # a self-confirmation carries no file
        fields = {
            "status": Todo.Status.DONE,
            "done_at": now,
            "confirmed_via": confirmed_via,
            "evidence_document_id": evidence_document_id,
            "evidence_note": evidence_note.strip()[:300],
        }
    else:
        fields = {
            "status": Todo.Status.OPEN,
            "done_at": None,
            "confirmed_via": "",
            "evidence_document_id": None,
            "evidence_note": "",
        }

    updated = Todo.objects.filter(pk=todo_id, candidate=candidate, version=expected_version).update(
        version=F("version") + 1, updated_at=now, **fields
    )
    if not updated:
        todo = Todo.objects.filter(pk=todo_id, candidate=candidate).first()
        if todo is None:
            raise Todo.DoesNotExist
        raise TodoConflict(todo)
    return Todo.objects.get(pk=todo_id)


# ---------------------------------------------------------------------------
# Sharing with family
# ---------------------------------------------------------------------------


def create_share_link(candidate) -> ShareLink:
    """One live link at a time: a new link revokes the old one."""
    from apps.candidates.models import Candidate

    with transaction.atomic():
        # Serialise per candidate: two taps on "Share" must not both see no
        # live link and both create one (the unique index would reject the second).
        Candidate.objects.select_for_update().get(pk=candidate.pk)
        ShareLink.objects.filter(candidate=candidate, revoked_at__isnull=True).update(
            revoked_at=timezone.now()
        )
        return ShareLink.objects.create(candidate=candidate)


def revoke_share_links(candidate) -> int:
    return ShareLink.objects.filter(candidate=candidate, revoked_at__isnull=True).update(
        revoked_at=timezone.now()
    )


def shared_view(token: str) -> dict | None:
    """What a parent sees: the plan, its cost and progress. No documents, no
    answers, no profile facts beyond the plan itself (principles C6)."""
    link = (
        ShareLink.objects.select_related("candidate__user")
        .filter(token=token, revoked_at__isnull=True)
        .first()
    )
    if link is None:
        return None
    ShareLink.objects.filter(pk=link.pk).update(last_viewed_at=timezone.now(), view_count=F("view_count") + 1)
    candidate = link.candidate
    pathway = plan_pathway(candidate)
    todos = candidate.todos.all()
    return {
        "shared_by": candidate.user.first_name or "The candidate",
        "plan": None
        if pathway is None
        else {
            "title": pathway.title,
            "steps": [{"name": s.name, "country": s.country, "status": s.status} for s in pathway.steps],
            "months_to_arrival": pathway.months_to_arrival,
            "leads_to_pr": pathway.leads_to_pr,
            "cost": {k: pathway.cost[k] for k in ("spend_ngn", "proof_of_funds_ngn", "complete")},
        },
        "progress": {
            "done": sum(1 for t in todos if t.status == Todo.Status.DONE),
            "open": sum(1 for t in todos if t.status == Todo.Status.OPEN),
        },
    }
