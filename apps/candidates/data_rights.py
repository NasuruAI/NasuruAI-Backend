"""Data rights (D5, B21): a copy of everything, and erasure.

**Export.** Everything Nasuru AI holds about a candidate, as a zip: one JSON
file of records and every file we store for them, decrypted. Rows are found
by following foreign keys from the candidate and their user account (and one
level on: a pack's answers, a card's events), so a model added later is
exported without anyone remembering to add it here. Secrets are never exported
(wrapped keys, token and code hashes). The zip is stored encrypted like every
other candidate file and can be downloaded for 7 days.

**Erasure.** After the password is re-entered, the candidate's data key is
**shredded first**, in the request: from that moment every copy of every file
(in storage, in any backup) is unreadable. A durable task then deletes the
files and the records. What remains is an ``ErasureRecord`` with no personal
data, an audit entry, and, as the law requires, payment records in the
agency's accounts. Scam reports they filed stay (they protect others) with
their words removed and no link back.
"""

from __future__ import annotations

import io
import json
import zipfile
from datetime import timedelta

from django.apps import apps as django_apps
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models, transaction
from django.utils import timezone

from apps.accounts.models import PhoneOtp
from apps.core import audit
from apps.core.models import AuditLog
from apps.taskq.api import enqueue

from . import vault
from .models import Candidate, DataExport, ErasureRecord

NASURU_APPS = (
    "candidates",
    "rules",
    "pathways",
    "billing",
    "jobs",
    "answerpacks",
    "catalogue",
    "notify",
    "tracking",
    "guidance",
    "coaching",
)
SECRET_FIELDS = {"wrapped_key", "token_hash", "code_hash", "token", "cache_key"}
EXPORT_LIFETIME = timedelta(days=7)
#: Rows that protect other people: kept on erasure, with the person's words and link removed.
KEPT_FOR_OTHERS = {"jobs.ScamReport"}
#: Owned but not worth exporting: earlier exports (a zip of zips) and upload fragments.
NOT_EXPORTED = {"candidates.DataExport", "candidates.UploadPart", "candidates.UploadSession"}


class DataRightsError(Exception):
    code = "data_rights_error"


# ---------------------------------------------------------------------------
# Finding what a candidate owns
# ---------------------------------------------------------------------------


def _models():
    return [m for label in NASURU_APPS for m in django_apps.get_app_config(label).get_models()]


def _fk_to(model, target) -> list[str]:
    return [
        f.name
        for f in model._meta.get_fields()
        if isinstance(f, (models.ForeignKey, models.OneToOneField)) and f.related_model is target
    ]


def owned_querysets(candidate) -> list[tuple[str, models.QuerySet]]:
    """``(label, queryset)`` for every row owned by the candidate or their user."""
    User = candidate.user.__class__
    direct: dict[type[models.Model], models.QuerySet] = {Candidate: Candidate.objects.filter(pk=candidate.pk)}
    for model in _models():
        if model is Candidate or model is ErasureRecord:
            continue
        query = models.Q()
        for name in _fk_to(model, Candidate):
            query |= models.Q(**{name: candidate})
        for name in _fk_to(model, User):
            if model._meta.label in KEPT_FOR_OTHERS:
                continue
            query |= models.Q(**{name: candidate.user})
        if query:
            direct[model] = model.objects.filter(query)
    found = dict(direct)
    for model in _models():  # one level on: rows that hang off an owned row
        if model in found or model._meta.label in KEPT_FOR_OTHERS:
            continue
        query = models.Q()
        for parent, parent_rows in direct.items():
            for name in _fk_to(model, parent):
                query |= models.Q(**{f"{name}__in": parent_rows})
        if query:
            found[model] = model.objects.filter(query)
    return [(model._meta.label, qs.distinct()) for model, qs in found.items()]


def _file_fields(model) -> list[str]:
    return [f.name for f in model._meta.concrete_fields if isinstance(f, models.FileField)]


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


def request_export(candidate, *, owner=None) -> DataExport:
    recent = candidate.exports.filter(created_at__gte=timezone.now() - timedelta(days=1)).exclude(
        status=DataExport.Status.FAILED
    )
    if recent.exists():
        return recent.first()
    with transaction.atomic():
        export = DataExport.objects.create(candidate=candidate)
        export.task_id = enqueue(
            "candidates.export",
            {"export_id": str(export.pk)},
            singleflight_key=f"candidates.export:{export.pk}",
            owner=owner,
        ).id
        export.save(update_fields=["task_id"])
    return export


def build_zip(candidate) -> bytes:
    buffer = io.BytesIO()
    records: dict[str, list[dict]] = {}
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        for label, queryset in owned_querysets(candidate):
            if label in NOT_EXPORTED:
                continue
            model = queryset.model
            files = _file_fields(model)
            rows = []
            for obj in queryset:
                row: dict[str, object] = {}
                for field in model._meta.concrete_fields:
                    if field.name in SECRET_FIELDS or isinstance(field, models.BinaryField):
                        continue
                    value = getattr(obj, field.attname)
                    if field.name in files:
                        stored = getattr(obj, field.name)
                        if not stored:
                            row[field.name] = None
                            continue
                        path = f"files/{label}/{obj.pk}-{field.name}{_extension(stored.name)}"
                        try:
                            archive.writestr(path, vault.read(stored, candidate))
                            row[field.name] = path
                        except Exception:  # noqa: BLE001 - a missing file shouldn't lose the rest of the export
                            row[field.name] = "(file missing)"
                        continue
                    row[field.name] = value
                rows.append(row)
            if rows:
                records[label] = rows
        archive.writestr(
            "data.json",
            json.dumps(
                {"exported_at": timezone.now(), "records": records},
                cls=DjangoJSONEncoder,
                indent=1,
                ensure_ascii=False,
            ),
        )
        archive.writestr(
            "README.txt",
            (
                "Your Nasuru AI data.\n\ndata.json holds every record we keep about you, grouped by type.\n"
                "files/ holds every file you uploaded or we generated for you, decrypted.\n"
                "Payment receipts are kept by Nasuru's accounts and are in your agency account's payment history.\n"
            ),
        )
    return buffer.getvalue()


def _extension(name: str) -> str:
    return "." + name.rsplit(".", 1)[-1] if "." in name.rsplit("/", 1)[-1] else ""


def finish_export(export_id) -> str:
    export = DataExport.objects.select_related("candidate__user").get(pk=export_id)
    content = build_zip(export.candidate)
    vault.save(export.file, f"{export.pk}.zip", export.candidate, content)
    export.status, export.size_bytes = DataExport.Status.READY, len(content)
    export.expires_at = timezone.now() + EXPORT_LIFETIME
    export.save(update_fields=["file", "status", "size_bytes", "expires_at", "updated_at"])
    audit.record(
        AuditLog.Action.DATA_EXPORT,
        actor=export.candidate.user,
        target=export,
        target_label="Nasuru AI data export",
    )
    return export.status


def expire_exports() -> int:
    """Beat, daily: exports are removed after 7 days."""
    count = 0
    for export in DataExport.objects.filter(status=DataExport.Status.READY, expires_at__lt=timezone.now()):
        if export.file:
            export.file.delete(save=False)
        export.status = DataExport.Status.EXPIRED
        export.save(update_fields=["file", "status", "updated_at"])
        count += 1
    return count


# ---------------------------------------------------------------------------
# Erasure
# ---------------------------------------------------------------------------


def request_erasure(user, *, password: str) -> ErasureRecord:
    if not user.check_password(password):
        raise DataRightsError("That password isn't right.")
    candidate = Candidate.objects.filter(user=user).first()
    if candidate is None:
        raise DataRightsError("There's no Nasuru AI data to erase.")
    now = timezone.now()
    with transaction.atomic():
        record = ErasureRecord.objects.create(candidate_ref=candidate.pk, requested_at=now)
        vault._data_key(
            candidate
        )  # make sure a key exists, so shredding is a real event even for a new account
        vault.shred(candidate)
        record.key_shredded_at = timezone.now()
        record.save(update_fields=["key_shredded_at"])
        audit.record(
            AuditLog.Action.DATA_ERASURE,
            actor=user,
            target_label=f"Nasuru AI data of candidate {candidate.pk}",
            metadata={"stage": "key shredded"},
        )
        enqueue(
            "candidates.erase",
            {"candidate_id": str(candidate.pk), "record_id": record.pk},
            singleflight_key=f"candidates.erase:{candidate.pk}",
        )
    return record


def erase(candidate_id, record_id) -> dict:
    """Delete the files, then the records. Idempotent: a re-run finds less to do."""
    from apps.jobs.models import ScamReport
    from apps.notifications.models import Notification

    record = ErasureRecord.objects.get(pk=record_id)
    candidate = Candidate.objects.select_related("user").filter(pk=candidate_id).first()
    deleted_files = 0
    if candidate is not None:
        user = candidate.user
        querysets = owned_querysets(candidate)
        for _, queryset in querysets:
            for name in _file_fields(queryset.model):
                for obj in queryset.exclude(**{name: ""}):
                    getattr(obj, name).delete(save=False)
                    deleted_files += 1
        with transaction.atomic():
            ScamReport.objects.filter(reporter=user).update(reporter=None, details="", anonymous=True)
            # Sign-in codes are keyed by number, not by account (US-001).
            if user.phone_e164:
                PhoneOtp.objects.filter(phone_e164=user.phone_e164).delete()
            # What Nasuru AI put in the agency inbox carries their details too.
            Notification.objects.filter(recipient=user, context__has_key="nasuru_delivery").delete()
            for label, queryset in querysets:
                if label != "candidates.Candidate":
                    queryset.model.objects.filter(pk__in=list(queryset.values_list("pk", flat=True))).delete()
            Candidate.objects.filter(pk=candidate_id).delete()
    ErasureRecord.objects.filter(pk=record.pk).update(
        completed_at=timezone.now(), files_deleted=record.files_deleted + deleted_files
    )
    return {"files_deleted": deleted_files}
