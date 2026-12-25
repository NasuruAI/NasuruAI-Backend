"""The candidate's dashboard: one read that summarises everything they're doing.

Each part reads what its own app already stores; nothing here is new state.
One section failing (a table missing in a partial deploy, a bad row) is logged
and left out rather than taking the whole dashboard down.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from django.db import transaction
from django.utils import timezone

from .models import Candidate

logger = logging.getLogger(__name__)

RECENT = 3
ACTIVITY = 8
#: Documents running out within this many days are called out.
EXPIRY_WARNING_DAYS = 90

#: Tracker states still in play, in the order a card moves through them.
ACTIVE_STATES = [
    "saved",
    "pack_ready",
    "applied",
    "interview",
    "offer",
    "visa_filed",
    "visa_decided",
]


def _plan(candidate: Candidate) -> dict | None:
    from apps.rules.models import Route

    from .models import DestinationChoice

    plan = getattr(candidate, "plan", None)
    if plan is not None:
        names = dict(Route.objects.filter(code__in=plan.steps).values_list("code", "name"))
        return {
            "country": plan.country,
            "steps": [{"code": code, "name": names.get(code, code)} for code in plan.steps],
            "chosen_at": plan.chosen_at,
        }
    choice = DestinationChoice.objects.filter(candidate=candidate, active=True).first()
    if choice is not None:
        return {"country": choice.country, "steps": [], "chosen_at": None}
    return None


def _todos(candidate: Candidate) -> dict:
    from apps.pathways.models import Todo

    todos = list(Todo.objects.filter(candidate=candidate))
    open_ = [t for t in todos if t.status == Todo.Status.OPEN]
    done = [t for t in todos if t.status == Todo.Status.DONE]
    return {
        "open": len(open_),
        "done": len(done),
        "total": len(open_) + len(done),
        "next": [{"id": t.pk, "title": t.title} for t in open_[:RECENT]],
    }


def _journey(candidate: Candidate) -> dict:
    from apps.gamification import services as journey

    state = journey.state(candidate)
    quests = state["quests"]
    upcoming = next((q for q in quests if q["status"] == "active"), None)
    return {
        "xp": state["xp"],
        "level": state["level"],
        "level_name": state["level_name"],
        "next_level_xp": state["next_level_xp"],
        "badges": len(state["badges"]),
        "quests_done": sum(1 for q in quests if q["status"] == "done"),
        "quests_total": len(quests),
        "next_quest": {"title": upcoming["title"], "href": upcoming["href"]} if upcoming else None,
    }


def _tracker(candidate: Candidate) -> dict:
    from apps.tracking.models import Application

    cards = list(Application.objects.filter(candidate=candidate, archived=False).order_by("-updated_at"))
    counts = Counter(card.state for card in cards)
    active = [card for card in cards if card.state in ACTIVE_STATES]
    return {
        "active": len(active),
        "applied": sum(counts[s] for s in ACTIVE_STATES[2:]),
        "interviews": counts["interview"],
        "offers": counts["offer"] + counts["visa_filed"] + counts["visa_decided"],
        "by_state": [{"state": s, "count": counts[s]} for s in ACTIVE_STATES if counts[s]],
        "recent": [
            {
                "id": card.pk,
                "kind": card.kind,
                "title": card.title,
                "organisation": card.organisation,
                "state": card.state,
                "state_label": card.get_state_display(),
                "updated_at": card.updated_at,
            }
            for card in active[:RECENT]
        ],
    }


def _study(candidate: Candidate) -> dict:
    from apps.applications.models import Application

    profile = getattr(candidate.user, "student_profile", None)
    if profile is None:
        return {"active": 0, "submitted": 0, "offers": 0}
    apps = list(Application.objects.filter(student=profile, archived_at__isnull=True))
    status = Application.Status
    live = [a for a in apps if a.status not in Application.CLOSED_STATUSES]
    return {
        "active": len(live),
        "submitted": sum(1 for a in apps if a.submitted_at is not None),
        "offers": sum(
            1 for a in apps if a.status in {status.OFFER, status.CONDITIONAL_OFFER, status.ACCEPTED_OFFER}
        ),
    }


def _deadlines(candidate: Candidate) -> dict:
    from apps.tracking import services as tracking

    today = timezone.localdate()
    upcoming = [d for d in tracking.deadlines_for(candidate) if d["date"] >= today]
    return {
        "upcoming": len(upcoming),
        "next": [
            {
                "id": d["id"],
                "title": d["title"],
                "organisation": d["organisation"],
                "date": d["date"],
                "days_left": (d["date"] - today).days,
            }
            for d in upcoming[:RECENT]
        ],
    }


def _documents(candidate: Candidate) -> dict:
    from apps.answerpacks.models import GeneratedDocument

    from .models import CandidateDocument

    today = timezone.localdate()
    vault = CandidateDocument.objects.filter(candidate=candidate)
    soon = today + timedelta(days=EXPIRY_WARNING_DAYS)
    expiring = vault.filter(expires_on__isnull=False, expires_on__lte=soon).order_by("expires_on")
    written = Counter(
        GeneratedDocument.objects.filter(
            candidate=candidate, status=GeneratedDocument.Status.READY
        ).values_list("kind", flat=True)
    )
    return {
        "uploaded": vault.count(),
        "expiring": [
            {
                "id": doc.pk,
                "name": doc.label or doc.get_kind_display(),
                "expires_on": doc.expires_on,
                "expired": doc.expires_on is not None and doc.expires_on < today,
            }
            for doc in expiring[:RECENT]
        ],
        "cvs": written["cv"],
        "cover_letters": written["cover_letter"],
        "statements": written["statement"],
    }


def _jobs(candidate: Candidate) -> dict:
    from apps.answerpacks.models import AnswerPack
    from apps.jobs.models import JobAlertSettings, SavedJob

    alerts = JobAlertSettings.objects.filter(candidate=candidate).first()
    return {
        "saved": SavedJob.objects.filter(candidate=candidate).count(),
        # Alerts are on unless the candidate turned them off.
        "alerts_on": alerts.enabled if alerts else True,
        "answer_packs": AnswerPack.objects.filter(
            candidate=candidate, status=AnswerPack.Status.READY
        ).count(),
    }


def _practice(candidate: Candidate) -> dict:
    from apps.coaching.models import Session

    sessions = Session.objects.filter(candidate=candidate)
    last = sessions.filter(status=Session.Status.COMPLETE).first()
    return {
        "sessions": sessions.exclude(status=Session.Status.FAILED).count(),
        "completed": sessions.filter(status=Session.Status.COMPLETE).count(),
        "last_at": last.updated_at if last else None,
    }


def _profile(candidate: Candidate) -> dict:
    from .models import ProfileFact, PublicProfile

    facts = Counter(
        ProfileFact.objects.filter(candidate=candidate)
        .exclude(status=ProfileFact.Status.REJECTED)
        .values_list("status", flat=True)
    )
    public = PublicProfile.objects.filter(candidate=candidate).first()
    return {
        "confirmed": facts[ProfileFact.Status.CONFIRMED],
        "to_check": facts[ProfileFact.Status.UNCONFIRMED],
        "shared": bool(public and public.enabled),
        "views": public.view_count if public else 0,
    }


def _subscription(candidate: Candidate) -> dict:
    from apps.billing import services as billing

    subscription = billing.active_subscription(candidate)
    plan = subscription.plan if subscription else billing.free_plan()
    return {
        "plan": plan.name,
        "paid": subscription is not None,
        "ends_at": subscription.ends_at if subscription else None,
    }


def _activity(candidate: Candidate) -> list[dict]:
    """The latest things the candidate did, newest first, across the app."""
    from apps.answerpacks.models import AnswerPack, GeneratedDocument
    from apps.coaching.models import Session
    from apps.gamification.models import CandidateAchievement
    from apps.gamification.quests import QUESTS
    from apps.pathways.models import Todo
    from apps.tracking.models import Event

    from .models import CandidateDocument

    items: list[dict] = []

    def add(kind: str, text: str, at, href: str) -> None:
        if at is not None:
            items.append({"kind": kind, "text": text, "at": at, "href": href})

    for todo in Todo.objects.filter(candidate=candidate, status=Todo.Status.DONE).order_by("-done_at")[
        :ACTIVITY
    ]:
        add("todo", f"Done: {todo.title}", todo.done_at, "/ai/plan")
    for event in (
        Event.objects.filter(application__candidate=candidate, application__archived=False)
        .select_related("application")
        .order_by("-created_at")[:ACTIVITY]
    ):
        label = event.application.title
        state = event.get_to_state_display()
        text = f"Saved {label}" if event.to_state == "saved" else f"{label}: {state}"
        add("application", text, event.created_at, "/ai/track")
    for doc in CandidateDocument.objects.filter(candidate=candidate).order_by("-created_at")[:ACTIVITY]:
        add("document", f"Uploaded {doc.label or doc.get_kind_display()}", doc.created_at, "/ai/documents")
    for written in GeneratedDocument.objects.filter(
        candidate=candidate, status=GeneratedDocument.Status.READY
    ).order_by("-updated_at")[:ACTIVITY]:
        add("writing", f"Wrote a {written.get_kind_display().lower()}", written.updated_at, "/ai/cv")
    for pack in AnswerPack.objects.filter(candidate=candidate, status=AnswerPack.Status.READY).order_by(
        "-completed_at"
    )[:ACTIVITY]:
        add("pack", "Answer pack ready", pack.completed_at, "/ai/packs")
    for session in Session.objects.filter(candidate=candidate, status=Session.Status.COMPLETE).order_by(
        "-updated_at"
    )[:ACTIVITY]:
        add("practice", "Finished an interview practice", session.updated_at, "/ai/interview")
    badges = {q.code: q.badge for q in QUESTS}
    for award in CandidateAchievement.objects.filter(candidate=candidate).order_by("-created_at")[:ACTIVITY]:
        add(
            "badge",
            f"Earned the {badges.get(award.quest_code, award.quest_code)} badge",
            award.created_at,
            "/ai/journey",
        )

    items.sort(key=lambda item: item["at"], reverse=True)
    return items[:ACTIVITY]


SECTIONS: dict[str, Callable[[Candidate], Any]] = {
    "plan": _plan,
    "todos": _todos,
    "journey": _journey,
    "tracker": _tracker,
    "study": _study,
    "deadlines": _deadlines,
    "documents": _documents,
    "jobs": _jobs,
    "practice": _practice,
    "profile": _profile,
    "subscription": _subscription,
    "activity": _activity,
}


def summary(candidate: Candidate) -> dict:
    out: dict[str, Any] = {"first_name": candidate.user.first_name}
    for name, build in SECTIONS.items():
        try:
            # A savepoint, so one failed query doesn't poison the request's transaction.
            with transaction.atomic():
                out[name] = build(candidate)
        except Exception:
            logger.exception("dashboard section %s failed", name)
            out[name] = None
    return out
