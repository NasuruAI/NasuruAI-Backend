"""Staff operations: the overview, ATS health, the task queue, candidate support.

Candidate support follows principle D5: staff see the account, plan, results
and tasks, but **no document** unless they state a reason. Opening one is
written to the candidate's own access log and the audit log, and the
candidate is told.
"""

from __future__ import annotations

import re
from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, Min, Q
from django.utils import timezone

from apps.accounts.models import AdminProfile
from apps.answerpacks import extract
from apps.answerpacks.models import FormSchema
from apps.core import audit
from apps.core.models import AuditLog
from apps.ingestion import http as ingest_http
from apps.notify import services as notify
from apps.taskq import api as taskq
from apps.taskq.models import TaskRun

from .models import AtsRegressionRun

if TYPE_CHECKING:
    from apps.candidates.models import CandidateDocument

ALERT_BELOW = Decimal("0.90")
FORMS_PER_ATS = 20
MIN_OVERLAP = 0.9
_SENSITIVE_KEY = re.compile(
    r"email|phone|name|token|passport|password|address|dob|birth|transcript|text", re.I
)


# ---------------------------------------------------------------------------
# ATS health (M3-10, US-603)
# ---------------------------------------------------------------------------


def _staff_with(flag: str):
    User = get_user_model()
    holders = AdminProfile.objects.filter(**{flag: True}).values_list("user_id", flat=True)
    return User.objects.filter(Q(pk__in=holders) | Q(role=User.Role.SUPERADMIN), is_active=True)


def check_ats(ats: str, run_on) -> AtsRegressionRun:
    """Re-read the forms we read before; a form passes if it still reads and
    keeps at least 90% of its field keys."""
    schemas = (
        FormSchema.objects.select_related("job")
        .filter(ats=ats, status=FormSchema.Status.READY, job__closed_at__isnull=True)
        .order_by("job_id", "-created_at")
        .distinct("job_id")[:FORMS_PER_ATS]
    )
    checked = passed = 0
    failing = []
    for schema in schemas:
        checked += 1
        stored = set(schema.fields.values_list("key", flat=True))
        try:
            read = extract.read_form(schema.job)
        except ingest_http.SourceFailed as exc:
            failing.append(
                {"job_id": str(schema.job_id), "reason": f"fetch failed: {exc}"[:200], "missing_keys": []}
            )
            continue
        now_keys = {field["key"] for field in read.fields}
        overlap = len(stored & now_keys) / max(len(stored), 1)
        if read.status == FormSchema.Status.READY and overlap >= MIN_OVERLAP:
            passed += 1
        else:
            failing.append(
                {
                    "job_id": str(schema.job_id),
                    "reason": read.error or f"{overlap:.0%} of fields still read",
                    "missing_keys": sorted(stored - now_keys)[:20],
                }
            )
    rate = (Decimal(passed) / Decimal(checked)).quantize(Decimal("0.0001")) if checked else None
    run, _ = AtsRegressionRun.objects.update_or_create(
        ats=ats,
        run_on=run_on,
        defaults={"checked": checked, "passed": passed, "rate": rate, "failing": failing},
    )
    if rate is not None and rate < ALERT_BELOW:
        alert(run)
    return run


def alert(run: AtsRegressionRun) -> int:
    """One alert per ATS per day: the ledger key carries both, and the row remembers."""
    with transaction.atomic():
        locked = AtsRegressionRun.objects.select_for_update().get(pk=run.pk)
        if locked.alerted:
            return 0
        sent = 0
        for user in _staff_with("can_operate_ai"):
            notify.schedule(
                user,
                key=f"ats-alert:{run.ats}:{run.run_on}",
                category="account",
                urgent=True,
                subject=f"{run.ats} extraction at {run.rate:.0%}",
                body=f"The nightly check read {run.passed} of {run.checked} {run.ats} forms correctly (below 90%).",
                action_url="/staff/ai/ats",
            )
            sent += 1
        locked.alerted = True
        locked.save(update_fields=["alerted", "updated_at"])
    return sent


def run_regression(run_on=None) -> list[dict]:
    run_on = run_on or timezone.localdate()
    return [
        {"ats": run.ats, "rate": str(run.rate) if run.rate is not None else None, "checked": run.checked}
        for run in (check_ats(ats, run_on) for ats in extract.ATS_WITH_BOARDS)
    ]


def ats_health(days: int = 30) -> list[dict]:
    since = timezone.localdate() - timedelta(days=days)
    rows: dict[str, dict] = {}
    for run in AtsRegressionRun.objects.filter(run_on__gte=since).order_by("run_on"):
        entry = rows.setdefault(run.ats, {"ats": run.ats, "history": [], "latest": None})
        point = {
            "date": run.run_on,
            "rate": str(run.rate) if run.rate is not None else None,
            "checked": run.checked,
        }
        entry["history"].append(point)
        entry["latest"] = {
            **point,
            "failing": run.failing,
            "below_target": run.rate is not None and run.rate < ALERT_BELOW,
        }
    return list(rows.values())


# ---------------------------------------------------------------------------
# The task queue (job-queue.md §9, US-604)
# ---------------------------------------------------------------------------


def mask(value):
    """Payloads shown to staff without personal data."""
    if isinstance(value, dict):
        return {k: ("***" if _SENSITIVE_KEY.search(str(k)) else mask(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [mask(v) for v in value]
    return value


def queue_stats() -> dict:
    now = timezone.now()
    queues: dict[str, dict] = {}
    for row in TaskRun.objects.values("queue", "state").annotate(n=Count("pk")):
        queues.setdefault(row["queue"], {"queue": row["queue"], "counts": {}, "lag_seconds": 0})["counts"][
            row["state"]
        ] = row["n"]
    due = TaskRun.objects.filter(
        state__in=[TaskRun.State.PENDING, TaskRun.State.DISPATCHED], not_before__lte=now
    )
    for due_row in due.values("queue").annotate(oldest=Min("not_before")):
        queues.setdefault(due_row["queue"], {"queue": due_row["queue"], "counts": {}, "lag_seconds": 0})
        queues[due_row["queue"]]["lag_seconds"] = int((now - due_row["oldest"]).total_seconds())
    dead = TaskRun.objects.filter(state=TaskRun.State.DEAD, finished_at__gte=now - timedelta(days=7))
    groups: dict[tuple, dict] = {}
    for task in dead.order_by("-finished_at")[:500]:
        key = (task.kind, (task.error or "")[:120])
        group = groups.setdefault(
            key,
            {"kind": task.kind, "error": key[1], "count": 0, "ids": [], "sample_payload": mask(task.payload)},
        )
        group["count"] += 1
        if len(group["ids"]) < 50:
            group["ids"].append(str(task.pk))
    return {
        "queues": sorted(queues.values(), key=lambda q: q["queue"]),
        "dead_last_7_days": sorted(groups.values(), key=lambda g: -g["count"]),
    }


def replay(task_ids: list, actor) -> dict:
    """Replay dead or cancelled tasks. Steps that already committed are skipped
    on the re-run (the effect ledger), so a replay never repeats an effect."""
    replayed = [str(task_id) for task_id in task_ids if taskq.replay(task_id)]
    audit.record(
        AuditLog.Action.UPDATE,
        actor=actor,
        target_label="task replay",
        metadata={"requested": [str(t) for t in task_ids], "replayed": replayed},
    )
    return {"replayed": replayed, "skipped": [str(t) for t in task_ids if str(t) not in replayed]}


# ---------------------------------------------------------------------------
# The overview (staff-console.md §2)
# ---------------------------------------------------------------------------


def overview() -> dict:
    from apps.jobs.models import Job, ScamReport
    from apps.rules.models import RuleVersion
    from apps.sources.models import ReviewItem
    from apps.sources.services import freshness_report

    now = timezone.now()
    today = timezone.localdate()
    return {
        "freshness": freshness_report(),
        "reviews_overdue": ReviewItem.objects.filter(
            status=ReviewItem.Status.OPEN, created_at__lt=now - timedelta(hours=48)
        ).count(),
        "stale_rules": RuleVersion.objects.filter(
            status=RuleVersion.Status.PUBLISHED, recheck_after__lt=now
        ).count(),
        "jobs_verified_today": Job.objects.filter(checked_at__date=today).count(),
        "scam_reports_open": ScamReport.objects.filter(status=ScamReport.Status.OPEN).count(),
        "dead_tasks_24h": TaskRun.objects.filter(
            state=TaskRun.State.DEAD, finished_at__gte=now - timedelta(hours=24)
        ).count(),
        "ats": [{"ats": row["ats"], **(row["latest"] or {})} for row in ats_health(days=2)],
    }


# ---------------------------------------------------------------------------
# Candidate support (staff-console.md §9, D5)
# ---------------------------------------------------------------------------


def find_candidates(query: str):
    from apps.candidates.models import Candidate

    query = query.strip()
    if len(query) < 4:
        return Candidate.objects.none()
    return Candidate.objects.select_related("user").filter(
        Q(user__email__iexact=query) | Q(user__phone=query) | Q(user__email__istartswith=query)
    )[:20]


def candidate_summary(candidate) -> dict:
    from apps.billing import services as billing
    from apps.candidates import services as candidate_services

    active = candidate_services.active_destination(candidate)
    recent_tasks = TaskRun.objects.filter(
        Q(owner=candidate.user) | Q(subject=f"candidate:{candidate.pk}")
    ).order_by("-created_at")[:20]
    return {
        "id": str(candidate.pk),
        "email": candidate.user.email,
        "name": candidate.user.get_full_name(),
        "joined": candidate.created_at,
        "destination": active.country if active else None,
        "plan": billing.entitlements(candidate),
        "profile_version": candidate.profile_version,
        "eligibility": [
            {"route": r.route.code, "status": r.status} for r in candidate.eligibility.select_related("route")
        ],
        "applications": candidate.applications.filter(archived=False).count(),
        "documents": [
            {
                "id": str(d.pk),
                "kind": d.kind,
                "label": d.label,
                "expires_on": d.expires_on,
                "created_at": d.created_at,
            }
            for d in candidate.documents.all()
        ],  # metadata only: no file, no filename
        "recent_tasks": [
            {
                "id": str(t.pk),
                "kind": t.kind,
                "state": t.state,
                "error": (t.error or "")[:200],
                "created_at": t.created_at,
            }
            for t in recent_tasks
        ],
    }


class SupportError(Exception):
    code = "support_error"


def open_document(staff, candidate, document_id, reason: str) -> tuple[bytes, CandidateDocument]:
    """A document, opened by staff for a stated reason. Logged three ways and the candidate is told."""
    from apps.candidates import services as candidate_services

    reason = " ".join((reason or "").split())
    if len(reason) < 10:
        raise SupportError("Say why you need to open this document (at least a sentence).")
    document = candidate.documents.get(pk=document_id)
    content = candidate_services.read_document(candidate, document, actor=staff)
    audit.record(
        AuditLog.Action.DOCUMENT_DOWNLOAD,
        actor=staff,
        target=document,
        target_label=f"{document.get_kind_display()} of candidate {candidate.pk}",
        metadata={"reason": reason},
    )
    notify.schedule(
        candidate.user,
        key=f"staff-opened:{document.pk}:{timezone.now():%Y%m%d%H%M%S}",
        category="account",
        subject="A Nasuru team member opened one of your documents",
        body=f"{staff.get_full_name() or 'A team member'} opened your {document.get_kind_display().lower()} to help with "
        f"your request: “{reason}”. You can see every access in your documents' access log.",
        action_url="/documents/access-log",
    )
    return content, document


def extend_subscription(staff, candidate, days: int, reason: str):
    from apps.billing.models import Subscription

    if not 1 <= days <= 90:
        raise SupportError("Extend by 1 to 90 days.")
    if len(" ".join(reason.split())) < 10:
        raise SupportError("Give a reason.")
    with transaction.atomic():
        subscription = (
            Subscription.objects.select_for_update()
            .filter(candidate=candidate, status="active")
            .order_by("-ends_at")
            .first()
        )
        if subscription is None:
            raise SupportError("There's no active subscription to extend.")
        before = subscription.ends_at
        subscription.ends_at = before + timedelta(days=days)
        subscription.save(update_fields=["ends_at", "updated_at"])
        audit.record(
            AuditLog.Action.UPDATE,
            actor=staff,
            target=subscription,
            target_label="subscription extended",
            changes={"ends_at": [before.isoformat(), subscription.ends_at.isoformat()]},
            metadata={"reason": reason},
        )
    return subscription


def recompute(staff, candidate) -> None:
    from apps.rules import services as rule_services

    with transaction.atomic():
        rule_services.enqueue_recompute(candidate.pk)
    audit.record(
        AuditLog.Action.UPDATE, actor=staff, target_label=f"eligibility recompute for {candidate.pk}"
    )
