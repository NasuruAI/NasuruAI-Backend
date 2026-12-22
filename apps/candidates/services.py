"""Profile operations. Every write that the rules engine can see bumps
``profile_version`` in the same transaction and announces it after commit."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from django.contrib.postgres.search import TrigramSimilarity
from django.db import IntegrityError, connection, transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.taskq import api as taskq

from . import funds, schemas, vault
from .models import (
    DESTINATIONS,
    Candidate,
    CandidateDocument,
    CandidateOccupation,
    DestinationChoice,
    DocumentAccess,
    OccupationCode,
    OccupationCrosswalk,
    ProfileFact,
    Questionnaire,
)
from .signals import profile_changed

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 15 * 1024 * 1024
SWITCH_COOLDOWN = timedelta(days=30)
FIRST_CHOICE_GRACE = timedelta(hours=24)

#: Magic bytes → content type. The extension and the declared type are ignored.
_SIGNATURES = (
    (b"%PDF-", "application/pdf"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"\xff\xd8\xff", "image/jpeg"),
)

#: Kinds read by the model. A passport is stored, never sent to an LLM here.
EXTRACTABLE = {
    CandidateDocument.Kind.CV,
    CandidateDocument.Kind.DEGREE,
    CandidateDocument.Kind.TRANSCRIPT,
    CandidateDocument.Kind.LANGUAGE_TEST,
}

#: Which classification each destination's rules are written in.
DESTINATION_SYSTEM = {
    "GB": OccupationCode.System.SOC2020,
    "CA": OccupationCode.System.NOC2021,
    "DE": OccupationCode.System.KLDB2010,
    "US": OccupationCode.System.ONET,
    "IE": OccupationCode.System.ISCO08,
    "NL": OccupationCode.System.ISCO08,
    "CH": OccupationCode.System.ISCO08,
}


class ProfileError(Exception):
    code = "profile_error"


class UploadRejected(ProfileError):
    code = "upload_rejected"


class VersionConflict(ProfileError):
    """The fact changed since the client read it."""

    code = "version_conflict"

    def __init__(self, fact: ProfileFact):
        super().__init__("This changed on another device.")
        self.fact = fact


class NotAllViewed(ProfileError):
    code = "not_all_viewed"

    def __init__(self, fact_ids: list):
        super().__init__("Look at every extracted item before confirming them all.")
        self.fact_ids = fact_ids


class UnsupportedDestination(ProfileError):
    code = "unsupported_destination"


class SwitchTooSoon(ProfileError):
    code = "switch_too_soon"

    def __init__(self, allowed_at: datetime):
        super().__init__(f"You can switch again on {allowed_at:%d %b %Y}.")
        self.allowed_at = allowed_at


# ---------------------------------------------------------------------------
# Candidate and version
# ---------------------------------------------------------------------------


def get_or_create_candidate(user) -> Candidate:
    candidate, _ = Candidate.objects.get_or_create(user=user)
    return candidate


def bump_profile_version(candidate_id) -> int:
    """Atomically raise the version and announce it after commit.

    The UPDATE takes the row lock, so concurrent bumps serialise and every
    change gets its own version number.
    """
    Candidate.objects.filter(pk=candidate_id).update(
        profile_version=F("profile_version") + 1, updated_at=timezone.now()
    )
    version = Candidate.objects.values_list("profile_version", flat=True).get(pk=candidate_id)
    transaction.on_commit(
        lambda: profile_changed.send(sender=Candidate, candidate_id=candidate_id, profile_version=version)
    )
    return version


def _lock_candidate(candidate_id) -> None:
    """Serialise structural changes for one candidate (job-queue.md §7)."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"candidate:{candidate_id}"])


# ---------------------------------------------------------------------------
# Documents
# ---------------------------------------------------------------------------


def sniff(head: bytes) -> str | None:
    for signature, content_type in _SIGNATURES:
        if head.startswith(signature):
            return content_type
    return None


@dataclass
class AddedDocument:
    document: CandidateDocument
    created: bool
    task_id: object = None


def add_document(candidate: Candidate, upload, kind: str, *, owner=None) -> AddedDocument:
    if kind not in CandidateDocument.Kind.values:
        raise UploadRejected(f"Unknown document kind {kind!r}.")
    if upload.size > MAX_UPLOAD_BYTES:
        raise UploadRejected(f"This file is {upload.size / 1024 / 1024:.1f} MB. The limit is 15 MB.")
    content = upload.read()
    content_type = sniff(content[:16])
    if content_type is None:
        raise UploadRejected("Upload a PDF, JPG or PNG.")
    digest = hashlib.sha256(content).hexdigest()

    existing = candidate.documents.filter(sha256=digest).first()
    if existing is not None:
        return AddedDocument(existing, False, existing.extraction_task_id)

    extractable = kind in EXTRACTABLE
    document = CandidateDocument(
        candidate=candidate,
        kind=kind,
        original_filename=(getattr(upload, "name", "") or "upload")[:255],
        content_type=content_type,
        size_bytes=len(content),
        sha256=digest,
        status=CandidateDocument.Status.EXTRACTING if extractable else CandidateDocument.Status.NOT_EXTRACTED,
    )
    vault.save(document.file, document.original_filename, candidate, content)
    try:
        with transaction.atomic():
            document.save()
            if extractable:
                enqueued = taskq.enqueue(
                    "candidates.extract_document",
                    {"document_id": str(document.pk)},
                    singleflight_key=f"candidates.extract:{document.pk}",
                    owner=owner,
                    subject=f"candidate:{candidate.pk}",
                )
                document.extraction_task_id = enqueued.id
                document.save(update_fields=["extraction_task_id"])
            log_access(candidate, document, DocumentAccess.Action.UPLOAD, actor=owner)
    except IntegrityError:
        # The same file arrived twice at once; the other request stored it.
        document.file.delete(save=False)
        winner = candidate.documents.get(sha256=digest)
        return AddedDocument(winner, False, winner.extraction_task_id)
    return AddedDocument(document, True, document.extraction_task_id)


def delete_document(candidate: Candidate, document_id, *, actor=None) -> None:
    """Remove the file and anything unconfirmed read from it. Confirmed facts
    stay: the candidate vouched for them, whatever happens to the scan."""
    with transaction.atomic():
        document = candidate.documents.select_for_update().get(pk=document_id)
        document.facts.exclude(status=ProfileFact.Status.CONFIRMED).delete()
        log_access(candidate, document, DocumentAccess.Action.DELETE, actor=actor)
        document.file.delete(save=False)
        document.delete()


# ---------------------------------------------------------------------------
# The vault (M5-1): access log, reading, details, expiry
# ---------------------------------------------------------------------------

PASSPORT_WARNING_MONTHS = 12
OTHER_WARNING_DAYS = 90


def log_access(candidate, document, action: str, *, actor=None, ip: str | None = None) -> None:
    """Every open, download, model read and delete leaves a row (US-501)."""
    if actor is None:
        label = "Nasuru (automatic)"
    elif actor.pk == candidate.user_id:
        label = "you"
    else:
        label = f"staff: {actor.get_full_name() or actor.email}"[:60]
    DocumentAccess.objects.create(
        candidate=candidate,
        document_id=document.pk,
        document_kind=document.kind,
        action=action,
        actor=actor,
        actor_label=label,
        ip_address=ip,
    )


def read_document(
    candidate, document, *, actor=None, ip: str | None = None, action=DocumentAccess.Action.DOWNLOAD
) -> bytes:
    content = vault.read(document.file, candidate)
    log_access(candidate, document, action, actor=actor, ip=ip)
    return content


def update_document_details(candidate, document_id, **details) -> CandidateDocument:
    document = candidate.documents.get(pk=document_id)
    for name in ("label", "issued_on", "expires_on"):
        if name in details:
            setattr(document, name, details[name])
    if document.issued_on and document.expires_on and document.expires_on <= document.issued_on:
        raise ValueError("A document expires after it's issued.")
    document.save(update_fields=["label", "issued_on", "expires_on", "updated_at"])
    return document


def expiry_warnings(candidate, today: date | None = None) -> list[dict]:
    """Documents running out: a passport with under 12 months left (visa
    applications usually need more), anything else within 90 days."""
    today = today or timezone.localdate()
    warnings = []
    for document in candidate.documents.filter(expires_on__isnull=False).order_by("expires_on"):
        days = (document.expires_on - today).days
        horizon = 365 if document.kind == CandidateDocument.Kind.PASSPORT else OTHER_WARNING_DAYS
        if days > horizon:
            continue
        warnings.append(
            {
                "document_id": str(document.pk),
                "kind": document.kind,
                "expires_on": document.expires_on,
                "days_left": days,
                "expired": days < 0,
                "message": _expiry_message(document, days),
            }
        )
    return warnings


def _expiry_message(document, days: int) -> str:
    name = document.label or f"Your {document.get_kind_display().lower()}"
    if days < 0:
        return f"{name} expired on {document.expires_on:%d %B %Y}."
    if document.kind == CandidateDocument.Kind.PASSPORT:
        return (
            f"{name} expires on {document.expires_on:%d %B %Y}. Many visas need at least six to twelve months "
            "left: renew it before you apply."
        )
    return f"{name} expires on {document.expires_on:%d %B %Y}."


def schedule_expiry_reminders(today: date | None = None) -> int:
    """Beat, daily: one reminder per document per threshold, through the
    exactly-once ledger (12 months for passports; 90 and 30 days for all)."""
    from apps.notify import services as notify

    today = today or timezone.localdate()
    scheduled = 0
    horizon = today + timedelta(days=366)
    for document in CandidateDocument.objects.select_related("candidate__user").filter(
        expires_on__gte=today, expires_on__lte=horizon
    ):
        if document.expires_on is None:  # excluded by the filter; keeps the arithmetic safe
            continue
        days = (document.expires_on - today).days
        thresholds = [365, 90, 30] if document.kind == CandidateDocument.Kind.PASSPORT else [90, 30]
        due = [t for t in thresholds if days <= t]
        if not due:
            continue
        threshold = min(due)
        notify.schedule(
            document.candidate.user,
            key=f"expiry:{document.pk}:{document.expires_on}:d{threshold}",
            category="deadline",
            subject=f"{document.label or document.get_kind_display()} expires in {days} days",
            body=_expiry_message(document, days),
            action_url="/documents",
            template="document_expiry",
            context={
                "document": document.label or document.get_kind_display(),
                "date": f"{document.expires_on:%d %B %Y}",
                "days": str(days),
            },
        )
        scheduled += 1
    return scheduled


def _dedupe_key(kind: str, data: dict) -> tuple:
    lower = lambda value: (value or "").strip().lower()  # noqa: E731
    if kind == "work":
        return (lower(data["title"]), lower(data["employer"]), data.get("start"))
    if kind == "education":
        return (lower(data["qualification"]), lower(data["institution"]))
    if kind == "certification":
        return (lower(data["name"]),)
    if kind == "test_score":
        return (data["test"], data.get("taken"))
    if kind == "language":
        return (lower(data["language"]),)
    return (lower(data.get("name")),)


def create_facts_from_extraction(document_id, extracted: dict) -> int:
    """Turn a validated extraction into unconfirmed facts. Items that fail
    validation are dropped rather than guessed at; duplicates of facts the
    candidate already has (from another document) are skipped."""
    with transaction.atomic():
        document = CandidateDocument.objects.select_for_update().get(pk=document_id)
        candidate = document.candidate
        existing = {
            (fact.kind, *_dedupe_key(fact.kind, fact.data))
            for fact in candidate.facts.exclude(status=ProfileFact.Status.REJECTED)
        }
        batches = [
            ("work", extracted.get("work", [])),
            ("education", extracted.get("education", [])),
            ("certification", extracted.get("certifications", [])),
            ("test_score", extracted.get("test_scores", [])),
            ("language", extracted.get("languages", [])),
            ("skill", [{"name": name, "page": None, "excerpt": ""} for name in extracted.get("skills", [])]),
        ]
        created = dropped = 0
        for kind, items in batches:
            for item in items:
                page, excerpt = item.get("page"), item.get("excerpt", "")
                payload = {k: v for k, v in item.items() if k not in ("page", "excerpt")}
                try:
                    data = schemas.validate_fact(kind, payload)
                except ValueError:
                    dropped += 1
                    continue
                key = (kind, *_dedupe_key(kind, data))
                if key in existing:
                    continue
                existing.add(key)
                ProfileFact.objects.create(
                    candidate=candidate,
                    kind=kind,
                    data=data,
                    origin=ProfileFact.Origin.EXTRACTED,
                    source_document=document,
                    source_page=page if isinstance(page, int) and page > 0 else None,
                    source_excerpt=(excerpt or "")[:1000],
                )
                created += 1
        document.status = CandidateDocument.Status.EXTRACTED
        document.facts_extracted = created
        document.extraction_error = f"{dropped} items could not be read reliably." if dropped else ""
        document.save(update_fields=["status", "facts_extracted", "extraction_error", "updated_at"])
    return created


def mark_extraction_failed(document_id, reason: str) -> None:
    CandidateDocument.objects.filter(pk=document_id).update(
        status=CandidateDocument.Status.FAILED, extraction_error=reason[:300], updated_at=timezone.now()
    )


# ---------------------------------------------------------------------------
# Facts: compare-and-set on every change
# ---------------------------------------------------------------------------


def _cas(candidate: Candidate, fact_id, expected_version: int, **fields) -> ProfileFact:
    now = timezone.now()
    with transaction.atomic():
        updated = ProfileFact.objects.filter(
            pk=fact_id, candidate=candidate, version=expected_version
        ).update(version=F("version") + 1, updated_at=now, **fields)
        if not updated:
            fact = ProfileFact.objects.filter(pk=fact_id, candidate=candidate).first()
            if fact is None:
                raise ProfileFact.DoesNotExist
            raise VersionConflict(fact)
        bump_profile_version(candidate.pk)
    return ProfileFact.objects.get(pk=fact_id)


def confirm_fact(candidate, fact_id, expected_version: int) -> ProfileFact:
    now = timezone.now()
    return _cas(
        candidate,
        fact_id,
        expected_version,
        status=ProfileFact.Status.CONFIRMED,
        confirmed_at=now,
        viewed_at=now,
    )


def edit_fact(candidate, fact_id, expected_version: int, data: dict) -> ProfileFact:
    """An edit is the candidate's own statement, so it confirms the fact."""
    kind = ProfileFact.objects.filter(pk=fact_id, candidate=candidate).values_list("kind", flat=True).first()
    if kind is None:
        raise ProfileFact.DoesNotExist
    clean = schemas.validate_fact(kind, data)
    now = timezone.now()
    return _cas(
        candidate,
        fact_id,
        expected_version,
        data=clean,
        status=ProfileFact.Status.CONFIRMED,
        confirmed_at=now,
        viewed_at=now,
    )


def reject_fact(candidate, fact_id, expected_version: int) -> ProfileFact:
    return _cas(candidate, fact_id, expected_version, status=ProfileFact.Status.REJECTED, confirmed_at=None)


def add_fact(candidate, kind: str, data: dict) -> ProfileFact:
    clean = schemas.validate_fact(kind, data)
    now = timezone.now()
    with transaction.atomic():
        fact = ProfileFact.objects.create(
            candidate=candidate,
            kind=kind,
            data=clean,
            origin=ProfileFact.Origin.ENTERED,
            status=ProfileFact.Status.CONFIRMED,
            confirmed_at=now,
            viewed_at=now,
        )
        bump_profile_version(candidate.pk)
    return fact


def mark_viewed(candidate, fact_ids) -> int:
    return candidate.facts.filter(pk__in=fact_ids, viewed_at__isnull=True).update(viewed_at=timezone.now())


def confirm_all_viewed(candidate) -> int:
    """ "Confirm remaining" — allowed only once every item has been looked at
    (principles D2: no blind bulk confirmation)."""
    with transaction.atomic():
        pending = candidate.facts.select_for_update().filter(status=ProfileFact.Status.UNCONFIRMED)
        unviewed = list(pending.filter(viewed_at__isnull=True).values_list("pk", flat=True))
        if unviewed:
            raise NotAllViewed(unviewed)
        now = timezone.now()
        count = pending.update(
            status=ProfileFact.Status.CONFIRMED, confirmed_at=now, version=F("version") + 1, updated_at=now
        )
        if count:
            bump_profile_version(candidate.pk)
    return count


# ---------------------------------------------------------------------------
# Questionnaire
# ---------------------------------------------------------------------------

REQUIRED_ANSWERS = (
    "nationality",
    "date_of_birth",
    "marital_status",
    "dependants",
    "savings_band",
    "previous_refusals",
    "open_to_study",
    "open_to_retrain",
)


def get_questionnaire(candidate) -> Questionnaire:
    questionnaire, _ = Questionnaire.objects.get_or_create(candidate=candidate)
    return questionnaire


def save_questionnaire(candidate, changes: dict) -> Questionnaire:
    with transaction.atomic():
        questionnaire = Questionnaire.objects.select_for_update().get(pk=get_questionnaire(candidate).pk)
        changed = False
        for field, value in changes.items():
            if getattr(questionnaire, field) != value:
                setattr(questionnaire, field, value)
                changed = True
        complete = all(getattr(questionnaire, field) not in (None, "") for field in REQUIRED_ANSWERS)
        if complete and questionnaire.completed_at is None:
            questionnaire.completed_at = timezone.now()
            changed = True
        if changed:
            questionnaire.save()
            bump_profile_version(candidate.pk)
    return questionnaire


# ---------------------------------------------------------------------------
# Destination: one active country, switching at most every 30 days
# ---------------------------------------------------------------------------


class OnboardingIncomplete(ProfileError):
    code = "no_destination"


def complete_onboarding(candidate: Candidate) -> Candidate:
    """Mark onboarding finished (web.md §4, step 7). Idempotent: the first
    completion time stands. Needs a destination: the last step shows its results."""
    if active_destination(candidate) is None:
        raise OnboardingIncomplete("Choose a destination first.")
    Candidate.objects.filter(pk=candidate.pk, onboarding_completed_at__isnull=True).update(
        onboarding_completed_at=timezone.now()
    )
    candidate.refresh_from_db(fields=["onboarding_completed_at"])
    return candidate


def active_destination(candidate) -> DestinationChoice | None:
    return candidate.destinations.filter(active=True).first()


def destination_status(candidate) -> dict:
    active = active_destination(candidate)
    history = list(candidate.destinations.order_by("-chosen_at"))
    in_grace = bool(active and len(history) == 1 and active.chosen_at > timezone.now() - FIRST_CHOICE_GRACE)
    next_allowed = None
    if active and not in_grace:
        next_allowed = active.chosen_at + SWITCH_COOLDOWN
        if next_allowed <= timezone.now():
            next_allowed = None
    return {
        "active": active,
        "history": history,
        "in_first_choice_grace": in_grace,
        "next_switch_allowed_at": next_allowed,
    }


def choose_destination(candidate, country: str) -> DestinationChoice:
    """First choice, a switch, or a return to an earlier country.

    Returning restores the earlier row (and with it that country's pipeline,
    which later modules key on the choice). The very first choice can be
    corrected freely for 24 hours: onboarding mistakes shouldn't cost a month.
    """
    country = (country or "").upper()
    if country not in DESTINATIONS:
        raise UnsupportedDestination(f"{country or 'That'} is not a destination Nasuru AI covers yet.")
    now = timezone.now()
    with transaction.atomic():
        _lock_candidate(candidate.pk)
        active = active_destination(candidate)
        if active and active.country == country:
            return active

        if active:
            ever = candidate.destinations.count()
            in_grace = ever == 1 and active.chosen_at > now - FIRST_CHOICE_GRACE
            if in_grace:
                active.country = country  # a correction, not a switch
                active.save(update_fields=["country", "updated_at"])
                bump_profile_version(candidate.pk)
                return active
            allowed_at = active.chosen_at + SWITCH_COOLDOWN
            if allowed_at > now:
                raise SwitchTooSoon(allowed_at)
            active.active = False
            active.archived_at = now
            active.save(update_fields=["active", "archived_at", "updated_at"])

        choice = candidate.destinations.filter(country=country).first()
        if choice is not None:
            choice.active, choice.chosen_at, choice.archived_at = True, now, None
            choice.save(update_fields=["active", "chosen_at", "archived_at", "updated_at"])
        else:
            choice = DestinationChoice.objects.create(candidate=candidate, country=country, chosen_at=now)
        bump_profile_version(candidate.pk)
    return choice


# ---------------------------------------------------------------------------
# Occupations
# ---------------------------------------------------------------------------


def search_occupations(query: str, system: str, limit: int = 10):
    query = (query or "").strip()
    if len(query) < 2:
        return OccupationCode.objects.none()
    return (
        OccupationCode.objects.filter(system=system)
        .annotate(similarity=TrigramSimilarity("title", query))
        .filter(Q(similarity__gt=0.15) | Q(title__icontains=query) | Q(code=query))
        .order_by("-similarity", "code")[:limit]
    )


def _confirmed_titles(candidate) -> list[str]:
    """Job titles to match, current roles first, then the most recent."""
    work = list(candidate.facts.filter(kind=ProfileFact.Kind.WORK, status=ProfileFact.Status.CONFIRMED))
    work.sort(key=lambda fact: fact.data.get("start") or "", reverse=True)
    work.sort(key=lambda fact: not fact.data.get("current"))  # stable: keeps recency within each group
    return [fact.data["title"] for fact in work]


def suggest_occupations(candidate, limit: int = 3) -> list[dict]:
    active = active_destination(candidate)
    system = (
        DESTINATION_SYSTEM.get(active.country, OccupationCode.System.ISCO08)
        if active
        else OccupationCode.System.ISCO08
    )
    suggestions: list[dict] = []
    seen: set[str] = set()
    for title in _confirmed_titles(candidate):
        for code in search_occupations(title, system, limit):
            if code.code in seen:
                continue
            seen.add(code.code)
            suggestions.append(
                {"system": code.system, "code": code.code, "title": code.title, "matched_title": title}
            )
            if len(suggestions) >= limit:
                return suggestions
    return suggestions


def crosswalk(system: str, code: str) -> dict[str, list[str]]:
    """Codes in every other system, directly or through ISCO-08."""
    mapped: dict[str, set[str]] = {}

    def add(from_system: str, from_code: str) -> list[tuple[str, str]]:
        rows = list(
            OccupationCrosswalk.objects.filter(from_system=from_system, from_code=from_code).values_list(
                "to_system", "to_code"
            )
        )
        rows += list(
            OccupationCrosswalk.objects.filter(to_system=from_system, to_code=from_code).values_list(
                "from_system", "from_code"
            )
        )
        for to_system, to_code in rows:
            if to_system != system:
                mapped.setdefault(to_system, set()).add(to_code)
        return rows

    direct = add(system, code)
    if system != OccupationCode.System.ISCO08:
        for to_system, to_code in direct:
            if to_system == OccupationCode.System.ISCO08:
                add(OccupationCode.System.ISCO08, to_code)
    return {key: sorted(values) for key, values in sorted(mapped.items())}


def set_occupation(candidate, system: str, code: str) -> CandidateOccupation:
    entry = OccupationCode.objects.get(system=system, code=code)
    with transaction.atomic():
        _lock_candidate(candidate.pk)
        candidate.occupations.filter(is_primary=True).delete()
        occupation = CandidateOccupation.objects.create(
            candidate=candidate, system=system, code=code, title=entry.title, mapped=crosswalk(system, code)
        )
        bump_profile_version(candidate.pk)
    return occupation


# ---------------------------------------------------------------------------
# The document the rules engine evaluates
# ---------------------------------------------------------------------------


def _month_index(value: str | None, *, end: bool) -> int | None:
    if not value:
        return None
    year = int(value[:4])
    month = int(value[5:7]) if len(value) >= 7 else (12 if end else 1)
    return year * 12 + (month - 1)


def months_of_experience(work: list[dict], today: date | None = None) -> int:
    """Total months worked, counting overlapping roles once."""
    today = today or timezone.now().date()
    now_index = today.year * 12 + (today.month - 1)
    months: set[int] = set()
    for role in work:
        start = _month_index(role.get("start"), end=False)
        if start is None:
            continue
        end = now_index if role.get("current") else _month_index(role.get("end"), end=True)
        if end is None:
            continue
        months.update(range(start, min(end, now_index) + 1))
    return len(months)


def age_on(date_of_birth: date | None, today: date | None = None) -> int | None:
    if date_of_birth is None:
        return None
    today = today or timezone.now().date()
    return (
        today.year
        - date_of_birth.year
        - ((today.month, today.day) < (date_of_birth.month, date_of_birth.day))
    )


def confirmed_profile(candidate: Candidate) -> dict:
    """Everything the rules engine may read — confirmed facts only (M1-3)."""
    candidate.refresh_from_db(fields=["profile_version"])
    facts = candidate.facts.filter(status=ProfileFact.Status.CONFIRMED).order_by("created_at")
    by_kind: dict[str, list[dict]] = {kind: [] for kind in ProfileFact.Kind.values}
    for fact in facts:
        by_kind[fact.kind].append(fact.data)
    questionnaire = get_questionnaire(candidate)
    occupation = candidate.occupations.filter(is_primary=True).first()
    active = active_destination(candidate)
    return {
        "candidate_id": str(candidate.pk),
        "profile_version": candidate.profile_version,
        "origin_country": candidate.origin_country,
        "destination": active.country if active else None,
        "questionnaire": {
            "nationality": questionnaire.nationality or None,
            "second_nationality": questionnaire.second_nationality or None,
            "age": age_on(questionnaire.date_of_birth),
            "marital_status": questionnaire.marital_status or None,
            "dependants": questionnaire.dependants,
            "partner_accompanying": questionnaire.partner_accompanying,
            "savings_band": questionnaire.savings_band or None,
            "previous_refusals": questionnaire.previous_refusals,
            "refusals": questionnaire.refusals,
            "open_to_study": questionnaire.open_to_study,
            "open_to_retrain": questionnaire.open_to_retrain,
        },
        "occupation": (
            {
                "system": occupation.system,
                "code": occupation.code,
                "title": occupation.title,
                "mapped": occupation.mapped,
            }
            if occupation
            else None
        ),
        "work": by_kind["work"],
        "education": by_kind["education"],
        "certifications": by_kind["certification"],
        "test_scores": by_kind["test_score"],
        "languages": by_kind["language"],
        "skills": [skill["name"] for skill in by_kind["skill"]],
        "derived": {"months_of_experience": months_of_experience(by_kind["work"])},
    }


# ---------------------------------------------------------------------------
# The funds checker (M5-3)
# ---------------------------------------------------------------------------


def funds_rule(route) -> dict:
    """The rule's numbers, each from sourced data, or None where we don't have it."""
    from apps.pathways.models import RouteCost
    from apps.sources.models import Fact

    rule = {
        "route": route.code if route else None,
        "required": None,
        "currency": "",
        "days": None,
        "max_age_days": None,
        "guidance_url": "",
    }
    if route is None:
        return rule
    proof = route.costs.filter(category=RouteCost.Category.PROOF_OF_FUNDS).select_related("source").first()
    if proof is not None:
        rule.update(
            required=str(proof.amount * proof.quantity),
            currency=proof.currency,
            guidance_url=proof.source.url,
        )
    facts = {
        fact.key: fact.value
        for fact in Fact.objects.filter(
            key__in=[f"funds.{route.code}.days", f"funds.{route.code}.max_age_days"]
        )
    }
    rule["days"] = facts.get(f"funds.{route.code}.days")
    rule["max_age_days"] = facts.get(f"funds.{route.code}.max_age_days")
    if not rule["guidance_url"] and route.guide_source_id:
        rule["guidance_url"] = route.guide_source.url
    return rule


def _convert(amount, from_currency: str, to_currency: str):
    """``(converted, " (at <rate> on <date>)")`` or None without rates."""
    from decimal import Decimal

    from apps.sources import fx

    try:
        if to_currency == "NGN":
            converted = fx.convert(amount, from_currency)
            return converted.converted, f" (converted at {converted.rate} on {converted.as_of:%d %b %Y})"
        to_ngn = fx.convert(amount, from_currency)
        rate = fx.latest_rate(to_currency, "NGN")
        return (to_ngn.converted / rate.rate).quantize(
            Decimal("0.01")
        ), f" (converted through NGN on {rate.as_of:%d %b %Y})"
    except (fx.NoRate, ValueError):
        return None


class FundsError(ProfileError):
    code = "funds_error"


def start_funds_check(candidate, document_ids: list, *, route_code: str | None = None, owner=None):
    from apps.rules.models import Route

    from .models import FundsCheck

    documents = list(candidate.documents.filter(pk__in=document_ids))
    if not documents or len(documents) != len(set(document_ids)):
        raise FundsError("Choose your uploaded bank statements.")
    if any(d.kind != CandidateDocument.Kind.BANK_STATEMENT for d in documents):
        raise FundsError("Only bank statements can be checked here.")
    route = None
    if route_code:
        route = Route.objects.filter(code=route_code).first()
        if route is None:
            raise FundsError(f"Unknown route {route_code!r}.")
    with transaction.atomic():
        check = FundsCheck.objects.create(candidate=candidate, route=route)
        check.documents.set(documents)
        enqueued = taskq.enqueue(
            "candidates.check_funds",
            {"check_id": str(check.pk)},
            singleflight_key=f"candidates.check_funds:{check.pk}",
            owner=owner,
            subject=f"candidate:{candidate.pk}",
        )
        check.task_id = enqueued.id
        check.save(update_fields=["task_id"])
    return check


def finish_funds_check(check_id, statements: list[dict]) -> str:
    from decimal import Decimal

    from .models import FundsCheck

    check = FundsCheck.objects.select_related("candidate__user", "route__guide_source").get(pk=check_id)
    rule = funds_rule(check.route)
    user = check.candidate.user
    results = funds.analyse(
        statements,
        holder_names=[f"{user.first_name} {user.last_name}".strip()],
        required=Decimal(rule["required"]) if rule["required"] else None,
        required_currency=rule["currency"],
        days_needed=int(rule["days"]) if rule["days"] else None,
        max_age_days=int(rule["max_age_days"]) if rule["max_age_days"] else None,
        convert=_convert,
    )
    results["rule"] = rule
    results["information_only"] = True
    FundsCheck.objects.filter(pk=check_id).update(
        status=FundsCheck.Status.DONE, extracted=statements, results=results, updated_at=timezone.now()
    )
    return results["verdict"]


def fail_funds_check(check_id, reason: str) -> str:
    from .models import FundsCheck

    FundsCheck.objects.filter(pk=check_id).update(
        status=FundsCheck.Status.FAILED, error=reason[:300], updated_at=timezone.now()
    )
    return "failed"
