"""Nasuru AI notifications: exactly once per channel (job-queue.md §8).

* :class:`Delivery` — the ledger. One row per (dedupe key, channel), so a
  scheduler that fires twice inserts nothing new, and a claim by conditional
  update means one sender per row.
* :class:`Device` — a phone or browser that receives push.
* :class:`Preference` — a candidate's choice per category and channel.

Email, WhatsApp and Telegram are sent through the agency's providers
(``apps.notifications``), and every delivered message also lands in the
agency inbox, so "was I told?" has one answer everywhere.
"""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.models import BaseModel


class Channel(models.TextChoices):
    IN_APP = "in_app", "In the app"
    PUSH = "push", "Push"
    EMAIL = "email", "Email"
    WHATSAPP = "whatsapp", "WhatsApp"
    TELEGRAM = "telegram", "Telegram"


class Category(models.TextChoices):
    DEADLINE = "deadline", "Deadlines"
    FOLLOW_UP = "follow_up", "Application follow-ups"
    JOB_ALERT = "job_alert", "New matching jobs"
    RULE_CHANGE = "rule_change", "Rule changes that affect you"
    TASK = "task", "Your answer packs, CVs and checks"
    ACCOUNT = "account", "Account and subscription"


class Device(BaseModel):
    class Platform(models.TextChoices):
        ANDROID = "android", "Android"
        IOS = "ios", "iOS"
        WEB = "web", "Web"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notify_devices"
    )
    token = models.CharField(max_length=512, unique=True, help_text="The FCM registration token.")
    platform = models.CharField(max_length=8, choices=Platform.choices)
    app_version = models.CharField(max_length=20, blank=True)
    enabled = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField()

    def __str__(self) -> str:
        return f"{self.platform} device for {self.user_id}"


class Preference(BaseModel):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notify_preferences"
    )
    category = models.CharField(max_length=12, choices=Category.choices)
    channel = models.CharField(max_length=10, choices=Channel.choices)
    enabled = models.BooleanField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "category", "channel"], name="one_notify_preference")
        ]

    def __str__(self) -> str:
        return f"{self.user_id} {self.category}/{self.channel}={self.enabled}"


class Delivery(BaseModel):
    class State(models.TextChoices):
        QUEUED = "queued", "Queued"
        SENDING = "sending", "Sending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"
        SUPPRESSED = "suppressed", "Suppressed"

    dedupe_key = models.CharField(max_length=200, help_text="e.g. deadline:<intake>:<date>:d30")
    channel = models.CharField(max_length=10, choices=Channel.choices)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="notify_deliveries"
    )
    category = models.CharField(max_length=12, choices=Category.choices)
    urgent = models.BooleanField(default=False, help_text="Ignores quiet hours and daily caps.")
    subject = models.CharField(max_length=200, blank=True)
    body = models.TextField()
    action_url = models.CharField(max_length=500, blank=True)
    template = models.CharField(
        max_length=40,
        blank=True,
        help_text="The kind of message (e.g. deadline), which picks its WhatsApp template.",
    )
    context = models.JSONField(
        default=dict, blank=True, help_text="The values that template needs, e.g. date and days."
    )
    state = models.CharField(max_length=10, choices=State.choices, default=State.QUEUED, db_index=True)
    not_before = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    sending_since = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    provider_message_id = models.CharField(max_length=200, blank=True)
    uncertain_resend = models.BooleanField(
        default=False,
        help_text="Resent after a crash between the provider accepting and our commit (measured).",
    )
    error = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ("not_before",)
        constraints = [
            models.UniqueConstraint(fields=["dedupe_key", "channel"], name="one_delivery_per_key_channel")
        ]
        indexes = [
            models.Index(fields=["state", "not_before"], name="notify_due", condition=Q(state="queued")),
            models.Index(fields=["recipient", "channel", "sent_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.dedupe_key} via {self.channel} ({self.state})"
