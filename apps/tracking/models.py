"""The application board (M5-4): every job and programme application, one card each.

* :class:`Application` — a card, moved only along :data:`TRANSITIONS`, each move
  a compare-and-set on ``version`` (job-queue.md §7).
* :class:`Event` — every move, who made it and when.
* :class:`Suggestion` — a proposed move (from the inbox classifier, M5-6),
  pinned to the version it saw. The candidate's own move always wins; a
  suggestion made stale by it is shown as outdated (US-503).
"""

from django.db import models
from django.db.models import Q

from apps.core.encryption import EncryptedTextField
from apps.core.models import BaseModel


class State(models.TextChoices):
    SAVED = "saved", "Saved"
    PACK_READY = "pack_ready", "Answers ready"
    APPLIED = "applied", "Applied"
    INTERVIEW = "interview", "Interview"
    OFFER = "offer", "Offer"
    VISA_FILED = "visa_filed", "Visa filed"
    VISA_DECIDED = "visa_decided", "Visa decided"
    ARRIVED = "arrived", "Arrived"
    REJECTED = "rejected", "Not successful"
    WITHDRAWN = "withdrawn", "Withdrawn"


#: Where each state may go. Nothing jumps ahead ("saved" can't become "offer").
TRANSITIONS: dict[str, set[str]] = {
    State.SAVED: {State.PACK_READY, State.APPLIED, State.WITHDRAWN},
    State.PACK_READY: {State.APPLIED, State.WITHDRAWN},
    State.APPLIED: {State.INTERVIEW, State.OFFER, State.REJECTED, State.WITHDRAWN},
    State.INTERVIEW: {State.OFFER, State.REJECTED, State.WITHDRAWN},
    State.OFFER: {State.VISA_FILED, State.REJECTED, State.WITHDRAWN},
    State.VISA_FILED: {State.VISA_DECIDED, State.WITHDRAWN},
    State.VISA_DECIDED: {State.ARRIVED, State.WITHDRAWN},
    State.ARRIVED: set(),
    State.REJECTED: set(),
    State.WITHDRAWN: set(),
}
#: Cards that can still receive deadline reminders: not applied yet.
BEFORE_APPLYING = {State.SAVED, State.PACK_READY}


class Application(BaseModel):
    class Kind(models.TextChoices):
        JOB = "job", "Job"
        PROGRAMME = "programme", "Study programme"

    class VisaOutcome(models.TextChoices):
        GRANTED = "granted", "Granted"
        REFUSED = "refused", "Refused"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="applications"
    )
    kind = models.CharField(max_length=10, choices=Kind.choices)
    job = models.ForeignKey("jobs.Job", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    programme = models.ForeignKey(
        "catalogue.Programme", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    intake = models.ForeignKey(
        "catalogue.Intake", null=True, blank=True, on_delete=models.SET_NULL, related_name="applications"
    )
    title = models.CharField(max_length=300, help_text="A snapshot: the card survives the posting closing.")
    organisation = models.CharField(max_length=300)
    country = models.CharField(max_length=2)
    state = models.CharField(max_length=14, choices=State.choices, default=State.SAVED)
    version = models.PositiveIntegerField(default=1)
    applied_at = models.DateTimeField(null=True, blank=True)
    visa_outcome = models.CharField(max_length=8, choices=VisaOutcome.choices, blank=True)
    notes = models.TextField(blank=True)
    archived = models.BooleanField(default=False)
    #: A job on a site we don't list, saved from the extension: the card has
    #: no ``job`` and links here instead.
    source_url = models.URLField(max_length=2000, blank=True)

    class Meta:
        ordering = ("-updated_at",)
        constraints = [
            models.UniqueConstraint(
                fields=["candidate", "job"],
                condition=Q(job__isnull=False, archived=False),
                name="one_card_per_job",
            ),
            models.UniqueConstraint(
                fields=["candidate", "programme", "intake"],
                nulls_distinct=False,
                condition=Q(programme__isnull=False, archived=False),
                name="one_card_per_programme_intake",
            ),
            models.UniqueConstraint(
                fields=["candidate", "source_url"],
                condition=Q(job__isnull=True, archived=False) & ~Q(source_url=""),
                name="one_card_per_external_job",
            ),
            models.CheckConstraint(
                condition=Q(kind="job", job__isnull=False)
                | Q(kind="programme", programme__isnull=False)
                | Q(job__isnull=True, programme__isnull=True),
                name="card_points_at_its_kind",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.title} ({self.state})"


class Event(models.Model):
    class Actor(models.TextChoices):
        CANDIDATE = "candidate", "You"
        SYSTEM = "system", "Nasuru"
        SUGGESTION = "suggestion", "Accepted suggestion"

    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="events")
    from_state = models.CharField(max_length=14, choices=State.choices, blank=True)
    to_state = models.CharField(max_length=14, choices=State.choices)
    version = models.PositiveIntegerField(help_text="The card's version after this move.")
    actor = models.CharField(max_length=10, choices=Actor.choices)
    note = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("created_at", "version")
        constraints = [
            models.UniqueConstraint(fields=["application", "version"], name="one_event_per_version")
        ]

    def __str__(self) -> str:
        return f"{self.application_id}: {self.from_state} → {self.to_state}"


class Suggestion(BaseModel):
    class Status(models.TextChoices):
        PENDING = "pending", "Waiting for you"
        ACCEPTED = "accepted", "Accepted"
        DISMISSED = "dismissed", "Dismissed"
        OUTDATED = "outdated", "Outdated: the card moved"

    application = models.ForeignKey(Application, on_delete=models.CASCADE, related_name="suggestions")
    proposed_state = models.CharField(max_length=14, choices=State.choices)
    based_on_version = models.PositiveIntegerField()
    source = models.CharField(max_length=40, help_text="e.g. email")
    summary = models.CharField(max_length=500, help_text="Why: e.g. 'Interview invitation from Acme, 3 Oct'.")
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.application_id} → {self.proposed_state} ({self.status})"


class InboxConnection(BaseModel):
    """A read-only link to the candidate's mailbox (US-504, M5-6).

    Only ``gmail.readonly`` is ever accepted: a grant with any broader scope is
    revoked and refused at connect time. The refresh token is encrypted at rest.
    Classified emails become board *suggestions*; nothing moves a card on its own."""

    class Status(models.TextChoices):
        ACTIVE = "active", "Connected"
        REVOKED = "revoked", "Access withdrawn at Google"
        ERROR = "error", "Failing"

    candidate = models.OneToOneField(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="inbox_connection"
    )
    provider = models.CharField(max_length=20, default="gmail")
    email_address = models.EmailField()
    refresh_token = EncryptedTextField()
    scopes = models.JSONField(default=list)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.ACTIVE)
    last_synced_at = models.DateTimeField(null=True, blank=True)
    last_error = models.CharField(max_length=300, blank=True)

    def __str__(self) -> str:
        return f"Inbox of {self.candidate_id} ({self.status})"


class InboxMessage(models.Model):
    """A message already looked at, so it is classified once. Holds the
    provider's id and what it was taken for, never its content."""

    connection = models.ForeignKey(InboxConnection, on_delete=models.CASCADE, related_name="messages")
    message_id = models.CharField(max_length=100)
    classified_as = models.CharField(max_length=14, blank=True)
    suggestion = models.ForeignKey(
        Suggestion, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    seen_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["connection", "message_id"], name="one_look_per_message")
        ]

    def __str__(self) -> str:
        return f"{self.message_id} ({self.classified_as or 'nothing'})"
