"""Moving cards, and the reminders that follow them (M5-4, M5-5, M4-6).

Every move is a compare-and-set (job-queue.md §7): the update matches the
version the client saw *and* a state the target may be reached from. If it
matches nothing we say why: the card moved since (409, with the current card)
or the move isn't allowed (400).

Reminders go through the B15 ledger, so each is sent once per channel:

* **Follow-up**, 10 working days after "applied", at 09:00. Suppressed if
  the card moves on first.
* **Deadlines**, 60, 30 and 7 days before an intake's deadline, while the
  card isn't applied yet. The key carries the date, so a moved deadline
  suppresses the old unsent reminders and schedules new ones; one already sent
  is never repeated.

Working days skip weekends only; public holidays are not modelled yet.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.notify import services as notify

from .models import BEFORE_APPLYING, TRANSITIONS, Application, Event, State, Suggestion

FOLLOW_UP_WORKING_DAYS = 10
DEADLINE_OFFSETS = (60, 30, 7)
REMINDER_HOUR = 9


class TrackingError(Exception):
    code = "tracking_error"


class InvalidMove(TrackingError):
    code = "invalid_move"


class Conflict(TrackingError):
    code = "version_conflict"

    def __init__(self, current: Application):
        super().__init__("This card changed since you loaded it.")
        self.current = current


def allowed_from(target: str) -> list[str]:
    return [source for source, targets in TRANSITIONS.items() if target in targets]


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------


def add_working_days(start: date, days: int) -> date:
    current = start
    while days > 0:
        current += timedelta(days=1)
        if current.weekday() < 5:
            days -= 1
    return current


def _at_morning(day: date) -> datetime:
    return timezone.make_aware(datetime.combine(day, time(REMINDER_HOUR, 0)))


# ---------------------------------------------------------------------------
# Reminders
# ---------------------------------------------------------------------------


def schedule_follow_up(app: Application) -> None:
    applied_on = timezone.localtime(app.applied_at).date()
    notify.schedule(
        app.candidate.user,
        key=f"followup:{app.pk}:{applied_on}",
        category="follow_up",
        subject=f"Follow up on {app.title}?",
        body=(
            f"It's been two weeks since you applied to {app.organisation}. A short, polite email asking about "
            "the timeline is normal and often helps."
        ),
        action_url=f"/applications/{app.pk}",
        send_at=_at_morning(add_working_days(applied_on, FOLLOW_UP_WORKING_DAYS)),
        template="follow_up",
        context={"title": app.title, "organisation": app.organisation},
    )


def schedule_deadlines(app: Application) -> int:
    intake = app.intake
    if intake is None or intake.deadline is None or app.state not in BEFORE_APPLYING or app.archived:
        return 0
    scheduled = 0
    for days in DEADLINE_OFFSETS:
        send_at = _at_morning(intake.deadline - timedelta(days=days))
        if send_at <= timezone.now():
            continue  # that reminder's moment has passed; the nearer ones still come
        notify.schedule(
            app.candidate.user,
            key=f"deadline:{app.pk}:{intake.pk}:{intake.deadline}:d{days}",
            category="deadline",
            subject=f"{days} days left: {app.title}",
            body=f"Applications for {app.title} at {app.organisation} close on {intake.deadline:%d %B %Y}.",
            action_url=f"/applications/{app.pk}",
            send_at=send_at,
            template="deadline",
            context={
                "title": app.title,
                "organisation": app.organisation,
                "date": f"{intake.deadline:%d %B %Y}",
                "days": str(days),
            },
        )
        scheduled += 1
    return scheduled


def _reminders_after_move(app: Application, before: str) -> None:
    if app.state == State.APPLIED:
        schedule_follow_up(app)
    if before == State.APPLIED or app.state in (State.REJECTED, State.WITHDRAWN):
        notify.suppress(f"followup:{app.pk}:")
    if app.state not in BEFORE_APPLYING:
        notify.suppress(f"deadline:{app.pk}:")


def reschedule_intake(intake_id) -> int:
    """A deadline moved: drop unsent reminders for it and plan new ones."""
    count = 0
    with transaction.atomic():
        for app in Application.objects.select_related("candidate__user", "intake").filter(
            intake_id=intake_id, archived=False, state__in=BEFORE_APPLYING
        ):
            notify.suppress(f"deadline:{app.pk}:")
            count += schedule_deadlines(app)
    return count


# ---------------------------------------------------------------------------
# Cards
# ---------------------------------------------------------------------------


def create_card(candidate, *, job=None, programme=None, intake=None) -> tuple[Application, bool]:
    if (job is None) == (programme is None):
        raise TrackingError("A card is for one job or one programme.")
    if intake is not None and intake.programme_id != getattr(programme, "pk", None):
        raise TrackingError("That intake belongs to a different programme.")
    live = Application.objects.filter(candidate=candidate, archived=False)
    existing = (
        live.filter(job=job).first() if job else live.filter(programme=programme, intake=intake).first()
    )
    if existing is not None:
        return existing, False
    with transaction.atomic():
        if job is not None:
            fields = {
                "kind": Application.Kind.JOB,
                "job": job,
                "title": job.title,
                "organisation": job.employer.name,
                "country": job.country,
            }
        else:
            fields = {
                "kind": Application.Kind.PROGRAMME,
                "programme": programme,
                "intake": intake,
                "title": programme.name,
                "organisation": programme.school.name,
                "country": programme.school.country_code,
            }
        app = Application.objects.create(candidate=candidate, **fields)
        Event.objects.create(application=app, to_state=State.SAVED, version=1, actor=Event.Actor.CANDIDATE)
        schedule_deadlines(app)
    return app, True


def track_from_page(
    candidate, *, url: str, title: str, organisation: str, applied: bool = False, job=None
) -> tuple[Application, bool]:
    """A board card for the job on this page, from the extension: the listed
    job's own card when we know it, otherwise one that links to the page.
    ``applied`` moves it to Applied (once; a card already past that is left)."""
    if job is not None:
        app, created = create_card(candidate, job=job)
    else:
        url = url[:2000]
        found = Application.objects.filter(
            candidate=candidate, job__isnull=True, source_url=url, archived=False
        ).first()
        created = False
        if found is not None:
            app = found
        else:
            try:
                with transaction.atomic():
                    app = Application.objects.create(
                        candidate=candidate,
                        kind=Application.Kind.JOB,
                        title=(title or "Job application")[:300],
                        organisation=organisation[:300],
                        country="",
                        source_url=url,
                    )
                    Event.objects.create(
                        application=app, to_state=State.SAVED, version=1, actor=Event.Actor.CANDIDATE
                    )
                created = True
            except IntegrityError:
                app = Application.objects.get(
                    candidate=candidate, job__isnull=True, source_url=url, archived=False
                )
    if applied and State.APPLIED in TRANSITIONS.get(app.state, set()):
        app = move(candidate, app.pk, State.APPLIED, app.version, note="Marked applied from the extension")
    return app, created


def move(
    candidate,
    app_id,
    to: str,
    expected_version: int,
    *,
    actor: str = Event.Actor.CANDIDATE,
    note: str = "",
    visa_outcome: str = "",
) -> Application:
    if to not in TRANSITIONS:
        raise InvalidMove(f"Unknown state {to!r}.")
    if to == State.VISA_DECIDED and visa_outcome not in Application.VisaOutcome.values:
        raise InvalidMove("Say whether the visa was granted or refused.")
    now = timezone.now()
    changes = {"state": to, "version": F("version") + 1, "updated_at": now}
    if to == State.APPLIED:
        changes["applied_at"] = now
    if to == State.VISA_DECIDED:
        changes["visa_outcome"] = visa_outcome
    with transaction.atomic():
        before = (
            Application.objects.filter(pk=app_id, candidate=candidate).values_list("state", flat=True).first()
        )
        if before is None:
            raise Application.DoesNotExist
        updated = Application.objects.filter(
            pk=app_id,
            candidate=candidate,
            version=expected_version,
            state__in=allowed_from(to),
            archived=False,
        ).update(**changes)
        app = (
            Application.objects.select_related("candidate__user", "intake")
            .filter(pk=app_id, candidate=candidate)
            .first()
        )
        if app is None:
            raise Application.DoesNotExist
        if not updated:
            if app.version != expected_version:
                raise Conflict(app)
            raise InvalidMove(f"A card can't go from “{State(app.state).label}” to “{State(to).label}”.")
        Event.objects.create(
            application=app, from_state=before, to_state=to, version=app.version, actor=actor, note=note[:500]
        )
        _reminders_after_move(app, before)
        # Anything the inbox proposed against an older version is now stale.
        app.suggestions.filter(status=Suggestion.Status.PENDING, based_on_version__lt=app.version).update(
            status=Suggestion.Status.OUTDATED, updated_at=now
        )
    return app


def edit_notes(candidate, app_id, notes: str, expected_version: int) -> Application:
    with transaction.atomic():
        updated = Application.objects.filter(pk=app_id, candidate=candidate, version=expected_version).update(
            notes=notes, version=F("version") + 1, updated_at=timezone.now()
        )
        app = Application.objects.filter(pk=app_id, candidate=candidate).first()
        if app is None:
            raise Application.DoesNotExist
        if not updated:
            raise Conflict(app)
    return app


def archive(candidate, app_id) -> None:
    with transaction.atomic():
        if Application.objects.filter(pk=app_id, candidate=candidate).update(
            archived=True, updated_at=timezone.now()
        ):
            notify.suppress(f"deadline:{app_id}:")
            notify.suppress(f"followup:{app_id}:")


# ---------------------------------------------------------------------------
# Suggestions (US-503)
# ---------------------------------------------------------------------------


def suggest(app: Application, proposed_state: str, *, source: str, summary: str) -> Suggestion:
    return Suggestion.objects.create(
        application=app,
        proposed_state=proposed_state,
        based_on_version=app.version,
        source=source,
        summary=summary[:500],
    )


def accept(candidate, suggestion_id) -> Application:
    suggestion = Suggestion.objects.select_related("application").get(
        pk=suggestion_id, application__candidate=candidate, status=Suggestion.Status.PENDING
    )
    try:
        app = move(
            candidate,
            suggestion.application_id,
            suggestion.proposed_state,
            suggestion.based_on_version,
            actor=Event.Actor.SUGGESTION,
            note=suggestion.summary,
        )
    except Conflict:
        Suggestion.objects.filter(pk=suggestion.pk).update(
            status=Suggestion.Status.OUTDATED, updated_at=timezone.now()
        )
        raise
    Suggestion.objects.filter(pk=suggestion.pk).update(
        status=Suggestion.Status.ACCEPTED, updated_at=timezone.now()
    )
    return app


def dismiss(candidate, suggestion_id) -> None:
    Suggestion.objects.filter(
        pk=suggestion_id, application__candidate=candidate, status=Suggestion.Status.PENDING
    ).update(status=Suggestion.Status.DISMISSED, updated_at=timezone.now())


def mark_pack_ready(candidate_id, job_id) -> None:
    """The system's own move, when an answer pack finishes. Never overrides the
    candidate: only a card still at "saved" moves, and only if nobody moved it first."""
    app = Application.objects.filter(
        candidate_id=candidate_id, job_id=job_id, archived=False, state=State.SAVED
    ).first()
    if app is None:
        return
    try:
        move(app.candidate, app.pk, State.PACK_READY, app.version, actor=Event.Actor.SYSTEM)
    except TrackingError:
        pass


def deadlines_for(candidate) -> list[dict]:
    """Every deadline on the candidate's own board (web.md §10.4): a
    programme card's intake deadline. Nothing beyond what's already tracked —
    only "application" deadlines exist here today; scholarship, deposit and
    visa deadlines aren't modelled yet."""
    cards = (
        Application.objects.filter(candidate=candidate, archived=False, intake__deadline__isnull=False)
        .select_related("intake")
        .order_by("intake__deadline")
    )
    results = []
    for card in cards:
        if card.intake is None:  # excluded by intake__deadline__isnull=False above; narrows for mypy
            continue
        results.append(
            {
                "id": card.pk,
                "type": "application",
                "kind": card.kind,
                "title": card.title,
                "organisation": card.organisation,
                "country": card.country,
                "state": card.state,
                "date": card.intake.deadline,
                "note": card.intake.deadline_note,
            }
        )
    return results
