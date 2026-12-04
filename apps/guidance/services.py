"""Guidance for the candidate: route Q&A, checklists, fees, credentials, arrival."""

from __future__ import annotations

from datetime import timedelta

from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.candidates.models import CandidateDocument, ProfileFact
from apps.jobs.normalize import normalize_name
from apps.rules.models import EligibilityResult, RuleVersion
from apps.sources import fx
from apps.taskq.api import enqueue

from . import ask
from .models import (
    ArrivalItem,
    ArrivalProgress,
    CredentialGuide,
    CredentialRequest,
    GuideAnswer,
    PortalFee,
)

DISCLAIMER = "Information from the official pages, not legal advice. Check the linked page before you act."


class GuidanceError(Exception):
    code = "guidance_error"


# ---------------------------------------------------------------------------
# Route Q&A (M5-8)
# ---------------------------------------------------------------------------


def ask_question(route, question: str, *, owner=None) -> tuple[GuideAnswer, bool]:
    """``(answer, fresh)``: a cached answer for the same question on the same
    page versions, or a new one being written."""
    question = " ".join(question.split())
    if len(question) < 8:
        raise GuidanceError("Ask a full question.")
    sources = ask.sources_for(route)
    if not sources:
        raise GuidanceError(
            "We don't hold this route's official pages yet, so we can't answer questions about it."
        )
    key = ask.cache_key(route, question, sources)
    existing = GuideAnswer.objects.filter(cache_key=key).first()
    if existing is not None and existing.status != GuideAnswer.Status.FAILED:
        GuideAnswer.objects.filter(pk=existing.pk).update(asked_count=F("asked_count") + 1)
        return existing, False
    try:
        with transaction.atomic():
            if existing is not None:  # a failed earlier attempt: try again
                existing.delete()
            answer = GuideAnswer.objects.create(route=route, question=question[:500], cache_key=key)
            answer.task_id = enqueue(
                "guidance.answer",
                {"answer_id": str(answer.pk)},
                singleflight_key=f"guidance.answer:{key}",
                owner=owner,
            ).id
            answer.save(update_fields=["task_id"])
    except IntegrityError:
        return GuideAnswer.objects.get(cache_key=key), False
    return answer, True


def store_answer(answer_id, result: dict) -> str:
    status = (
        GuideAnswer.Status.ANSWERED if result["status"] == "answered" else GuideAnswer.Status.NOT_IN_SOURCES
    )
    GuideAnswer.objects.filter(pk=answer_id).update(
        status=status,
        answer=result["answer"],
        citations=result["citations"],
        partial=result.get("partial", False),
        updated_at=timezone.now(),
    )
    return status


# ---------------------------------------------------------------------------
# Route checklists (M5-2)
# ---------------------------------------------------------------------------


def checklist(candidate, route) -> list[dict]:
    """What the route needs, ticked from the candidate's eligibility trace and vault.

    Built from the route's published rules (each is a requirement), plus
    researcher items for things that aren't rules (a TB certificate, a CoS).
    """
    result = EligibilityResult.objects.filter(candidate=candidate, route=route).first()
    outcomes = {
        entry.get("key"): entry.get("outcome")
        for entry in (result.trace if result else [])
        if entry.get("key")
    }
    today = timezone.localdate()
    # The latest un-expired document of each kind, so a "done" document item can
    # point the candidate straight at the file that satisfies it (viewable in the
    # documents page, not just ticked).
    held: dict[str, CandidateDocument] = {}
    for doc in candidate.documents.filter(Q(expires_on__isnull=True) | Q(expires_on__gte=today)).order_by(
        "-created_at"
    ):
        held.setdefault(doc.kind, doc)
    items, covered = [], set()
    for item in route.checklist.select_related("source").order_by("order"):
        status, why = "todo", ""
        matched: CandidateDocument | None = None
        if item.document_kind:
            label = (
                CandidateDocument.Kind(item.document_kind).label
                if item.document_kind in CandidateDocument.Kind.values
                else item.document_kind
            )
            matched = held.get(item.document_kind)
            status, why = (
                ("done", f"{label} is in your documents.")
                if matched
                else ("todo", f"Add your {label.lower()}.")
            )
        if item.rule_key:
            covered.add(item.rule_key)
            outcome = outcomes.get(item.rule_key)
            if outcome == "pass":
                status, why = "done", "Your profile meets this."
            elif outcome == "fail" and status != "done":
                status, why = "todo", "Your profile doesn't meet this yet."
        items.append(
            {
                "key": item.key,
                "title": item.title,
                "detail": item.detail,
                "status": status,
                "why": why,
                "source_url": item.source.url,
                "stale": item.is_stale,
                "document_kind": item.document_kind,
                "document": _document_ref(matched),
            }
        )
    today_rules = (
        RuleVersion.objects.select_related("source")
        .filter(route=route, status=RuleVersion.Status.PUBLISHED, effective_from__lte=today)
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gt=today))
    )
    for rule in today_rules.order_by("key"):
        if rule.key in covered:
            continue
        outcome = outcomes.get(rule.key)
        status = {"pass": "done", "fail": "todo"}.get(outcome or "", "unknown")
        text = rule.gap_text.replace(
            "{value}", f"{rule.value:,}" if isinstance(rule.value, (int, float)) else str(rule.value or "")
        )
        items.append(
            {
                "key": rule.key,
                "title": rule.description,
                "detail": text if status != "done" else "",
                "status": status,
                "why": {
                    "done": "Your profile meets this.",
                    "todo": "Not met yet.",
                    "unknown": "We need more from your profile to tell.",
                }[status],
                "source_url": rule.source.url,
                "stale": rule.is_stale,
                "document_kind": "",
                "document": None,
            }
        )
    return items


def _document_ref(doc: CandidateDocument | None) -> dict | None:
    """A thin reference to the vault file that satisfies a document item, enough
    for the documents page to label it and open it in an expanded preview."""
    if doc is None:
        return None
    return {
        "id": str(doc.pk),
        "title": doc.label or doc.original_filename,
        "filename": doc.original_filename,
        "kind": doc.kind,
    }


# ---------------------------------------------------------------------------
# Fees in naira (M5-11)
# ---------------------------------------------------------------------------


def fees(country: str) -> list[dict]:
    rows = []
    for fee in PortalFee.objects.select_related("source").filter(country=country):
        converted = None
        if fee.currency.upper() == "NGN":
            converted = {"converted": str(fee.amount), "rate": "1", "as_of": None}
        else:
            try:
                converted = fx.convert(fee.amount, fee.currency).as_dict()
            except fx.NoRate:
                converted = None
        rows.append(
            {
                "id": str(fee.pk),
                "portal": fee.portal,
                "label": fee.label,
                "amount": str(fee.amount),
                "currency": fee.currency,
                "naira": converted,
                "card_notes": fee.card_notes,
                "alternatives": fee.alternatives,
                "url": fee.url,
                "source_url": fee.source.url,
                "verified_at": fee.verified_at,
                "stale": fee.is_stale,
            }
        )
    return rows


# ---------------------------------------------------------------------------
# Credentials (M5-12)
# ---------------------------------------------------------------------------


def find_guides(query: str):
    wanted = normalize_name(query)
    return (
        CredentialGuide.objects.filter(normalized_institution__icontains=wanted)[:20]
        if wanted
        else CredentialGuide.objects.none()
    )


class _Blank(dict):
    def __missing__(self, key):
        return f"[{key}]"


def request_letter(candidate, guide: CredentialGuide, recipient: str) -> str:
    """The guide's letter with the candidate's own details; gaps stay visible as [placeholders]."""
    user = candidate.user
    degree = candidate.facts.filter(
        status=ProfileFact.Status.CONFIRMED,
        kind="education",
        data__institution__icontains=guide.institution.split(",")[0][:40],
    ).first()
    values = _Blank(
        name=f"{user.first_name} {user.last_name}".strip() or "[name]", recipient=recipient or "[recipient]"
    )
    if degree is not None:
        values["degree"] = degree.data.get("qualification", "[degree]")
        values["year"] = (degree.data.get("end") or "")[:4] or "[year]"
    try:
        return guide.letter_template.format_map(values)
    except (ValueError, IndexError):  # a stray brace in the researcher's template: show it as written
        return guide.letter_template


def update_request(candidate, request_id, *, version: int, **changes) -> CredentialRequest:
    with transaction.atomic():
        updated = CredentialRequest.objects.filter(
            pk=request_id, candidate=candidate, version=version
        ).update(version=F("version") + 1, updated_at=timezone.now(), **changes)
        current = CredentialRequest.objects.filter(pk=request_id, candidate=candidate).first()
        if current is None:
            raise CredentialRequest.DoesNotExist
        if not updated:
            raise GuidanceError("This changed on another device. Reload and try again.")
    return current


# ---------------------------------------------------------------------------
# Arrival (M5-10)
# ---------------------------------------------------------------------------


def arrival(candidate, country: str, city: str = "", arrived_on=None) -> list[dict]:
    items = (
        ArrivalItem.objects.select_related("source")
        .filter(country=country)
        .filter(Q(city="") | Q(city__iexact=city))
    )
    done = dict(ArrivalProgress.objects.filter(candidate=candidate).values_list("item_id", "done_at"))
    rows = []
    for item in items.order_by("order"):
        due = None
        if arrived_on and item.due_within_days is not None:
            due = arrived_on + timedelta(days=item.due_within_days)
        rows.append(
            {
                "id": str(item.pk),
                "category": item.category,
                "title": item.title,
                "detail": item.detail,
                "city": item.city,
                "due_within_days": item.due_within_days,
                "due_by": due,
                "scam_warning": item.is_scam_warning,
                "done_at": done.get(item.pk),
                "source_url": item.source.url,
                "stale": item.is_stale,
            }
        )
    return rows


def set_arrival_done(candidate, item_id, done: bool) -> None:
    if done:
        ArrivalProgress.objects.get_or_create(
            candidate=candidate, item_id=item_id, defaults={"done_at": timezone.now()}
        )
    else:
        ArrivalProgress.objects.filter(candidate=candidate, item_id=item_id).delete()
