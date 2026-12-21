"""Hand off to a human, only on an informed yes (US-404, M4-7).

The candidate first reads a disclosure: the agency is a sister company and may
earn a commission from schools. Only an explicit opt-in to *that version* of
the text creates a referral; until then nothing about the candidate is shared
with the agency. The agency's counsellors (``can_manage_students``) then see
the request, with the programmes the candidate named, and work it.
"""

from __future__ import annotations

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.models import AdminProfile, User
from apps.notifications.models import Notification
from apps.notifications.services import create_notification
from apps.schools.models import Programme

from .models import AgencyHandoff

#: Bump when the wording changes, so every consent records what was read.
DISCLOSURE_VERSION = "2026-09-24"
DISCLOSURE = (
    "Nasuru Agency is a sister company of Nasuru AI. If you ask it to handle your "
    "university applications, it may earn a commission from the schools you apply to. "
    "That never changes what Nasuru AI shows or recommends to you. "
    "If you say yes, we share your name, contact details, destination and the "
    "programmes you picked with the agency's counsellors, and nothing else. "
    "You can withdraw at any time."
)


class HandoffError(Exception):
    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def disclosure() -> dict:
    return {"version": DISCLOSURE_VERSION, "text": DISCLOSURE}


def open_handoff(candidate) -> AgencyHandoff | None:
    return AgencyHandoff.objects.filter(candidate=candidate, status__in=AgencyHandoff.OPEN).first()


def request(
    candidate, *, consent: bool, disclosure_version: str, programme_ids=(), message: str = ""
) -> AgencyHandoff:
    """Refer the candidate to the agency. Raises :class:`HandoffError` without
    an explicit yes to the current disclosure, or if a request is already open."""
    if consent is not True:
        raise HandoffError("Tick the box to say you've read and agree to this.", code="consent_required")
    if disclosure_version != DISCLOSURE_VERSION:
        raise HandoffError(
            "The disclosure has changed since you opened it. Please read it again.", code="disclosure_changed"
        )
    programmes = list(Programme.objects.filter(pk__in=list(programme_ids)))
    if len(programmes) != len(set(programme_ids)):
        raise HandoffError("One of those programmes doesn't exist.", code="unknown_programme")
    try:
        with transaction.atomic():
            handoff = AgencyHandoff.objects.create(
                candidate=candidate,
                message=message.strip()[:2000],
                disclosure_version=disclosure_version,
                consented_at=timezone.now(),
            )
            handoff.programmes.set(programmes)
            transaction.on_commit(lambda: _tell_the_agency(handoff))
    except IntegrityError as exc:
        raise HandoffError(
            "You already have a request with the agency. Withdraw it first to send a new one.",
            code="already_open",
        ) from exc
    return handoff


def withdraw(candidate, handoff_id) -> AgencyHandoff:
    with transaction.atomic():
        handoff = (
            AgencyHandoff.objects.select_for_update()
            .filter(pk=handoff_id, candidate=candidate, status__in=AgencyHandoff.OPEN)
            .first()
        )
        if handoff is None:
            raise HandoffError("There's no open request to withdraw.", code="not_open")
        handoff.status = AgencyHandoff.Status.WITHDRAWN
        handoff.closed_at = timezone.now()
        handoff.save(update_fields=["status", "closed_at", "updated_at"])
    return handoff


def update_by_staff(handoff: AgencyHandoff, *, status: str | None, assigned_to=None, staff_note=None):
    """Staff move a request on. A withdrawn request is the candidate's decision
    and stays withdrawn."""
    if handoff.status == AgencyHandoff.Status.WITHDRAWN:
        raise HandoffError("The candidate withdrew this request.", code="withdrawn")
    if status == AgencyHandoff.Status.WITHDRAWN:
        raise HandoffError("Only the candidate can withdraw a request.", code="invalid_status")
    fields = ["updated_at"]
    if status and status != handoff.status:
        handoff.status = status
        handoff.closed_at = timezone.now() if status == AgencyHandoff.Status.CLOSED else None
        fields += ["status", "closed_at"]
    if assigned_to is not None:
        handoff.assigned_to = assigned_to
        fields.append("assigned_to")
    if staff_note is not None:
        handoff.staff_note = staff_note
        fields.append("staff_note")
    handoff.save(update_fields=fields)
    return handoff


def counsellors() -> list[User]:
    """Who hears about a new request: the student's assigned counsellor, if any,
    else every active member of staff who manages students."""
    profiles = AdminProfile.objects.filter(can_manage_students=True).values("user_id")
    return list(
        User.objects.filter(is_active=True)
        .filter(Q(pk__in=profiles) | Q(role=User.Role.SUPERADMIN))
        .distinct()
    )


def _tell_the_agency(handoff: AgencyHandoff) -> None:
    user = handoff.candidate.user
    profile = getattr(user, "student_profile", None)
    assigned = getattr(profile, "assigned_counsellor", None)
    recipients = [assigned] if assigned is not None and assigned.is_active else counsellors()
    name = user.get_full_name() or user.identifier
    for staff in recipients:
        create_notification(
            recipient=staff,
            category=Notification.Category.APPLICATION,
            subject="A Nasuru AI candidate asked for help",
            body=f"{name} asked the agency to handle their university applications.",
            action_url=f"/staff/handoffs/{handoff.pk}",
        )
