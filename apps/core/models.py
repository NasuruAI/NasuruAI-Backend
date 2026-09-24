import uuid

from django.conf import settings
from django.db import models


class TimeStampedModel(models.Model):
    """created_at / updated_at on everything — cheap now, priceless in support."""

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class UUIDModel(models.Model):
    """
    UUID primary key for anything exposed over the API.

    Sequential integers on student/application/payment URLs leak volume and
    invite enumeration; these records are addressed by opaque id instead.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    class Meta:
        abstract = True


class BaseModel(UUIDModel, TimeStampedModel):
    class Meta:
        abstract = True


class ArchivableQuerySet(models.QuerySet):
    def active(self):
        return self.filter(archived_at__isnull=True)

    def archived(self):
        return self.filter(archived_at__isnull=False)


class ArchivableModel(models.Model):
    """
    Soft-archive instead of delete.

    Plan §10: a withdrawn or rejected student's record is archived, never
    deleted — both for our own history and for accreditation review. Hard
    deletion is reserved for NDPR erasure requests, which go through
    apps.accounts.services.erase_student() so the erasure is itself logged.
    """

    archived_at = models.DateTimeField(null=True, blank=True, db_index=True)
    archived_reason = models.CharField(max_length=255, blank=True)

    objects = ArchivableQuerySet.as_manager()

    class Meta:
        abstract = True

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None

    def archive(self, reason: str = "") -> None:
        from django.utils import timezone

        self.archived_at = timezone.now()
        self.archived_reason = reason
        fields = ["archived_at", "archived_reason"]
        if hasattr(self, "updated_at"):  # every archivable model today is also timestamped
            fields.append("updated_at")
        self.save(update_fields=fields)


class AuditLog(TimeStampedModel):
    """
    Append-only record of every sensitive action (plan §7.9).

    Written through apps.core.audit.record(); rows are never updated or deleted
    from application code. If you find yourself wanting to edit one, you want a
    new row instead.
    """

    class Action(models.TextChoices):
        CREATE = "create", "Created"
        UPDATE = "update", "Updated"
        DELETE = "delete", "Deleted"
        ARCHIVE = "archive", "Archived"
        LOGIN = "login", "Logged in"
        LOGIN_FAILED = "login_failed", "Login failed"
        PUBLISH = "publish", "Published"
        DOCUMENT_VERIFY = "document_verify", "Document verified"
        DOCUMENT_REJECT = "document_reject", "Document rejected"
        DOCUMENT_DOWNLOAD = "document_download", "Document downloaded"
        PAYMENT_STATUS_CHANGE = "payment_status_change", "Payment status changed"
        PAYMENT_REFUND = "payment_refund", "Payment refunded"
        GATEWAY_CONFIG_CHANGE = "gateway_config_change", "Gateway config changed"
        REFERRAL_PAYOUT = "referral_payout", "Referral payout"
        CHECKLIST_RESYNC = "checklist_resync", "Checklist re-synced"
        PERMISSION_CHANGE = "permission_change", "Permission changed"
        DATA_EXPORT = "data_export", "Data exported"
        DATA_ERASURE = "data_erasure", "Data erased"

    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="audit_entries",
        help_text="Null for system/automated actions (e.g. webhook processing).",
    )
    actor_label = models.CharField(
        max_length=255,
        blank=True,
        help_text="Denormalised actor identity, kept readable after the user is deleted.",
    )
    action = models.CharField(max_length=40, choices=Action.choices, db_index=True)

    # Generic target, stored as strings so an audit row survives the target's deletion.
    target_type = models.CharField(max_length=100, blank=True, db_index=True)
    target_id = models.CharField(max_length=64, blank=True, db_index=True)
    target_label = models.CharField(max_length=255, blank=True)

    changes = models.JSONField(
        default=dict,
        blank=True,
        help_text="{'field': {'from': x, 'to': y}} — never store raw secrets or document contents.",
    )
    metadata = models.JSONField(default=dict, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=400, blank=True)

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["target_type", "target_id", "-created_at"]),
            models.Index(fields=["actor", "-created_at"]),
        ]

    def __str__(self) -> str:
        return f"{self.created_at:%Y-%m-%d %H:%M} {self.actor_label or 'system'} {self.action} {self.target_label}"


class LlmCall(TimeStampedModel):
    """One row per model request, successful or not (apps.core.llm).

    The per-candidate cost ledger and the daily budget alert read this table.
    Prompts and outputs are deliberately NOT stored: they carry personal data,
    and a metering table is the wrong place to keep it.
    """

    tier = models.CharField(max_length=16, db_index=True)
    model = models.CharField(max_length=64)
    purpose = models.CharField(
        max_length=64, db_index=True, help_text="The call site, e.g. answerpacks.why_us."
    )
    subject = models.CharField(
        max_length=128,
        blank=True,
        db_index=True,
        help_text="Opaque reference to what the call was about, e.g. candidate:<uuid>.",
    )
    ok = models.BooleanField(default=True)
    error_code = models.CharField(max_length=40, blank=True)
    stop_reason = models.CharField(max_length=32, blank=True)
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_read_input_tokens = models.PositiveIntegerField(default=0)
    cache_creation_input_tokens = models.PositiveIntegerField(default=0)
    latency_ms = models.PositiveIntegerField(default=0)
    request_id = models.CharField(max_length=64, blank=True)

    class Meta:
        ordering = ("-created_at",)

    def __str__(self) -> str:
        return f"{self.purpose} {self.model} {'ok' if self.ok else self.error_code}"


class IdempotencyRecord(models.Model):
    """The first response to an ``Idempotency-Key``, replayed for any retry.

    Written in the same transaction as the request's own changes
    (apps.core.idempotency), so the record exists exactly when the effect does:
    a request that rolled back leaves no record and can be retried for real.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=128)
    method = models.CharField(max_length=8)
    path = models.CharField(max_length=512)
    request_hash = models.CharField(max_length=64)
    response_status = models.PositiveSmallIntegerField()
    response_body = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["user", "key"], name="one_record_per_idempotency_key"),
        ]

    def __str__(self) -> str:
        return f"{self.method} {self.path} [{self.key}]"
