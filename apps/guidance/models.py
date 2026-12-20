"""Guidance (build plan, Module 5): what to do, from official sources only.

* :class:`GuideAnswer` — a question about a route, answered only from that
  route's official pages, every claim with a verified quote (M5-8). Answers are
  shared: the same question on the same page versions is answered once.
* :class:`ChecklistItem` — what a route needs (CoS, TB certificate, funds…),
  ticked from the candidate's eligibility and vault (M5-2).
* :class:`PortalFee` — a fee paid to a foreign portal, in naira at today's
  rate, with which cards work (M5-11).
* :class:`CredentialGuide` / :class:`CredentialRequest` — getting transcripts
  from a Nigerian university (M5-12).
* :class:`ArrivalItem` / :class:`ArrivalProgress` — the first weeks in a city (M5-10).
* :class:`HelpTopic`, :class:`HelpConversation`, :class:`HelpMessage` — the help
  assistant: travel questions answered from the official pages and Nasuru's own
  help topics, and a person on WhatsApp when asked for.

Every row a candidate reads is ``SourcedModel`` and maintained by researchers.
"""

from django.conf import settings
from django.db import models

from apps.core.models import BaseModel
from apps.sources.models import SourcedModel


class GuideAnswer(BaseModel):
    class Status(models.TextChoices):
        ANSWERING = "answering", "Answering"
        ANSWERED = "answered", "Answered"
        NOT_IN_SOURCES = "not_in_sources", "Not in the official pages"
        FAILED = "failed", "Failed"

    route = models.ForeignKey("rules.Route", on_delete=models.CASCADE, related_name="guide_answers")
    question = models.CharField(max_length=500)
    cache_key = models.CharField(
        max_length=64, unique=True, help_text="Route, normalised question and the versions of the pages read."
    )
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ANSWERING)
    answer = models.TextField(blank=True)
    citations = models.JSONField(
        default=list, blank=True, help_text="[{source_id, name, url, quote, page_changed}]"
    )
    partial = models.BooleanField(
        default=False, help_text="Some sentences couldn't be verified and were left out."
    )
    task_id = models.UUIDField(null=True, blank=True)
    asked_count = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.route_id}: {self.question[:60]}"


class ChecklistItem(SourcedModel, BaseModel):
    route = models.ForeignKey("rules.Route", on_delete=models.CASCADE, related_name="checklist")
    key = models.SlugField(max_length=64)
    title = models.CharField(max_length=200)
    detail = models.TextField(blank=True)
    document_kind = models.CharField(
        max_length=24, blank=True, help_text="Done when the vault holds a current one."
    )
    rule_key = models.SlugField(
        max_length=64, blank=True, help_text="Done when this rule passes for the candidate."
    )
    order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("route", "order")
        constraints = [models.UniqueConstraint(fields=["route", "key"], name="one_checklist_item_per_key")]

    def __str__(self) -> str:
        return f"{self.route_id}: {self.title}"


class PortalFee(SourcedModel, BaseModel):
    portal = models.CharField(max_length=120, help_text="e.g. uni-assist, UCAS, VFS Global")
    country = models.CharField(max_length=2, db_index=True)
    label = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    currency = models.CharField(max_length=3)
    url = models.URLField(max_length=1000, blank=True)
    card_notes = models.TextField(
        blank=True, help_text="Which Nigerian cards usually work, limits, FX surcharges."
    )
    alternatives = models.TextField(
        blank=True, help_text="Domiciliary accounts, virtual dollar cards, a sponsor paying…"
    )
    order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("country", "order", "portal")

    def __str__(self) -> str:
        return f"{self.portal}: {self.label}"


class CredentialGuide(SourcedModel, BaseModel):
    institution = models.CharField(max_length=300)
    normalized_institution = models.CharField(max_length=300, db_index=True)
    steps = models.JSONField(default=list, help_text="Ordered steps as the registry states them.")
    typical_days = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="As reported; a range lives in the notes."
    )
    fee_text = models.CharField(max_length=300, blank=True)
    delivery_options = models.TextField(blank=True, help_text="e.g. direct to WES/uni-assist, courier")
    letter_template = models.TextField(
        blank=True, help_text="Placeholders: {name}, {matric}, {degree}, {year}, {recipient}"
    )
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ("institution",)

    def __str__(self) -> str:
        return self.institution


class CredentialRequest(BaseModel):
    class Status(models.TextChoices):
        PLANNED = "planned", "Not started"
        REQUESTED = "requested", "Requested"
        PAID = "paid", "Fee paid"
        DISPATCHED = "dispatched", "Sent by the university"
        RECEIVED = "received", "Received"

    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="credential_requests"
    )
    guide = models.ForeignKey(
        CredentialGuide, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    institution = models.CharField(max_length=300)
    recipient = models.CharField(
        max_length=200, help_text="Who it's going to: WES, uni-assist, a university…"
    )
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PLANNED)
    requested_on = models.DateField(null=True, blank=True)
    notes = models.TextField(blank=True)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.institution} → {self.recipient} ({self.status})"


class ArrivalItem(SourcedModel, BaseModel):
    class Category(models.TextChoices):
        REGISTRATION = "registration", "Registration"
        IMMIGRATION = "immigration", "Immigration status"
        BANK = "bank", "Banking"
        HEALTH = "health", "Health insurance and GP"
        TAX = "tax", "Tax and social security"
        HOUSING = "housing", "Housing (and scams)"
        OTHER = "other", "Other"

    country = models.CharField(max_length=2, db_index=True)
    city = models.CharField(max_length=120, blank=True, help_text="Blank: applies everywhere in the country.")
    category = models.CharField(max_length=14, choices=Category.choices)
    title = models.CharField(max_length=200)
    detail = models.TextField(blank=True)
    due_within_days = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="Days after arrival, if the law sets one."
    )
    is_scam_warning = models.BooleanField(default=False)
    order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("country", "order")

    def __str__(self) -> str:
        return f"{self.country}/{self.city or '*'}: {self.title}"


class ArrivalProgress(BaseModel):
    candidate = models.ForeignKey(
        "candidates.Candidate", on_delete=models.CASCADE, related_name="arrival_progress"
    )
    item = models.ForeignKey(ArrivalItem, on_delete=models.CASCADE, related_name="+")
    done_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["candidate", "item"], name="one_progress_per_item")]

    def __str__(self) -> str:
        return f"{self.candidate_id} done {self.item_id}"


class HelpTopic(BaseModel):
    """One of Nasuru's own help pages (how a feature works, accounts, privacy).

    The help assistant may answer from these as well as from the official
    pages, quoting them word for word, so keep each one factual."""

    slug = models.SlugField(max_length=64, unique=True)
    title = models.CharField(max_length=200)
    body = models.TextField(help_text="Plain sentences. The assistant quotes them word for word.")
    link = models.CharField(max_length=200, blank=True, help_text="An app page about it, e.g. /ai/documents.")
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveSmallIntegerField(default=100)

    class Meta:
        ordering = ("display_order", "title")

    def __str__(self) -> str:
        return self.title


class HelpConversation(BaseModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="help_conversations"
    )

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"Help conversation {self.pk}"


class HelpMessage(BaseModel):
    class Role(models.TextChoices):
        USER = "user", "User"
        ASSISTANT = "assistant", "Assistant"

    class Kind(models.TextChoices):
        QUESTION = "question", "Question"
        ANSWERING = "answering", "Being answered"
        ANSWER = "answer", "Answer from verified pages"
        NOT_FOUND = "not_found", "Not in the verified pages"
        OFF_TOPIC = "off_topic", "Not about moving abroad or Nasuru"
        GREETING = "greeting", "Greeting"
        HUMAN = "human", "Handed to a person"
        FAILED = "failed", "Failed"

    conversation = models.ForeignKey(HelpConversation, on_delete=models.CASCADE, related_name="messages")
    role = models.CharField(max_length=10, choices=Role.choices)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    text = models.TextField(blank=True)
    route = models.SlugField(max_length=64, blank=True, help_text="The route page the user was on.")
    citations = models.JSONField(default=list, blank=True, help_text="[{source_id, name, url, quote}]")
    partial = models.BooleanField(default=False)
    task_id = models.UUIDField(null=True, blank=True)

    class Meta:
        ordering = ("created_at",)

    def __str__(self) -> str:
        return f"{self.role}: {self.text[:60]}"
