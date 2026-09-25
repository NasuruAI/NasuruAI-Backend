"""New matching jobs, announced once (US-204, M2-7).

A daily pass looks at jobs that became visible in each candidate's active
destination since their last digest, scores them against the confirmed profile
with the same fit the search uses, and sends one digest listing the strong
ones. The story's two guarantees:

* **At most one digest per day by default.** The digest is scheduled on the
  exactly-once notification ledger with the key ``job-alert:<candidate>:<day>``,
  so a double-fired beat or a retried pass cannot send a second one; the
  settings row is locked per candidate so two passes do not both do the work.
* **Never the same job twice.** ``JobAlertSent`` is unique per (candidate, job)
  and is written in the same transaction as the digest.

What counts as a match: with saved searches that have alerts on, a job has
to match at least one of them (the same filters the search uses); with none,
any strong job in the active destination does.

Which channels the digest uses (WhatsApp, push, email, Telegram) is the
candidate's ``job_alert`` notification preference.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.candidates.models import Candidate, DestinationChoice
from apps.notify import services as notify
from apps.notify.models import Category

from . import filters, fit, services
from .models import Job, JobAlertSent, JobAlertSettings

logger = logging.getLogger(__name__)

#: How far back the first digest looks, before a candidate has had one.
FIRST_LOOKBACK = timedelta(days=7)
#: Jobs scored per candidate per pass; the newest win.
MAX_SCORED = 300


def settings_for(candidate: Candidate) -> JobAlertSettings:
    row, _ = JobAlertSettings.objects.get_or_create(candidate=candidate)
    return row


def matches(candidate: Candidate, alert: JobAlertSettings, *, since) -> list[tuple[Job, fit.Fit]]:
    """Strong, not yet announced, visible jobs in the active destination, best first."""
    active = candidate_services.active_destination(candidate)
    if active is None:
        return []
    announced = JobAlertSent.objects.filter(candidate=candidate).values("job_id")
    jobs = (
        services.listing_queryset(active.country)
        # New to the site, or newly verified: a job only becomes visible once
        # its checks pass, which can be a day after it was first seen.
        .filter(Q(first_seen_at__gte=since) | Q(checked_at__gte=since))
        .exclude(pk__in=announced)
    )
    searches = [
        filters.Filters.from_dict(search.filters) for search in candidate.job_searches.filter(alerts=True)
    ]
    wanted: dict | None = None  # job id -> the searches it matched
    if searches:
        wanted = {}
        for search in searches:
            for pk in filters.saved_search_queryset(jobs, search).values_list("pk", flat=True):
                wanted.setdefault(pk, []).append(search)
        jobs = jobs.filter(pk__in=list(wanted))
    jobs = jobs.prefetch_related("checks").order_by("-first_seen_at")[:MAX_SCORED]
    profile = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
    strong = []
    for job in jobs:
        if wanted is not None and not any(filters.keep(job, search) for search in wanted[job.pk]):
            continue
        result = fit.compute(job, profile)
        if not result.excluded and result.score >= alert.min_fit:
            strong.append((job, result))
    strong.sort(key=lambda pair: (pair[1].score, pair[0].trust_score or 0), reverse=True)
    return strong[: alert.max_jobs]


def _message(found: list[tuple[Job, fit.Fit]]) -> tuple[str, str]:
    subject = "1 new job matches you" if len(found) == 1 else f"{len(found)} new jobs match you"
    lines = [
        f"• {job.title} — {job.employer.name}, {job.location_text or job.country} (fit {result.score})"
        for job, result in found
    ]
    return subject, "\n".join([*lines, "", "Each one passed our sponsor and scam checks."])


def digest(candidate: Candidate, today: date | None = None) -> int:
    """Send today's digest for one candidate. Returns the number of jobs announced."""
    today = today or timezone.localdate()
    settings_for(candidate)  # alerts are on until the candidate turns them off
    with transaction.atomic():
        alert = JobAlertSettings.objects.select_for_update().get(candidate=candidate)
        if not alert.enabled or alert.last_digest_on == today:
            return 0
        if alert.last_digest_on:
            since = timezone.make_aware(datetime.combine(alert.last_digest_on, time.min))
        else:
            since = timezone.now() - FIRST_LOOKBACK
        found = matches(candidate, alert, since=since)
        alert.last_digest_on = today
        alert.save(update_fields=["last_digest_on", "updated_at"])
        if not found:
            return 0
        JobAlertSent.objects.bulk_create(
            [
                JobAlertSent(candidate=candidate, job=job, digest_on=today, fit_score=result.score)
                for job, result in found
            ],
            ignore_conflicts=True,
        )
        subject, body = _message(found)
        notify.schedule(
            candidate.user,
            key=f"job-alert:{candidate.pk}:{today.isoformat()}",
            category=Category.JOB_ALERT,
            subject=subject,
            body=body,
            action_url="/ai/jobs?sort=recent",
        )
    return len(found)


def run_digests(today: date | None = None) -> dict:
    """Beat, daily: one digest per candidate who has alerts on and a destination."""
    today = today or timezone.localdate()
    candidates = (
        Candidate.objects.filter(pk__in=DestinationChoice.objects.filter(active=True).values("candidate_id"))
        .exclude(job_alert_settings__enabled=False)
        .select_related("user")
    )
    sent = announced = 0
    for candidate in candidates.iterator():
        try:
            count = digest(candidate, today)
        except Exception:  # noqa: BLE001 - one candidate's failure must not stop the rest
            logger.exception("Job alert digest failed for candidate %s", candidate.pk)
            continue
        if count:
            sent += 1
            announced += count
    return {"digests": sent, "jobs": announced}
