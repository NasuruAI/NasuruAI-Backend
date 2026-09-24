"""Postings in, verified jobs out.

* :func:`process_postings` — turn ingested postings into deduplicated jobs,
  one per destination country, and queue each changed job for verification.
* :func:`store_checks` — write a verification's results and the score.
* Moderation, and the sponsor-register import that re-checks affected jobs.

Concurrency: two polls can carry the same job (the same role on Greenhouse and
Adzuna). Employers and jobs are created with ``get_or_create`` against unique
keys, so the loser of a race reads the winner's row. Content updates write only
content columns and verification writes only trust columns, so neither can
overwrite the other.
"""

from __future__ import annotations

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.candidates.models import DESTINATIONS
from apps.ingestion.models import RawPosting
from apps.taskq.api import enqueue

from . import checks
from .models import Employer, Job, JobCheck, JobSource, SponsorRegisterEntry
from .normalize import canonical_key, domain_of, normalize_name, normalize_title

REGISTRY_RECHECK = timedelta(days=30)


def _countries(posting: RawPosting) -> list[str]:
    countries = [code for code in posting.countries if code in DESTINATIONS]
    if not countries and posting.feed.country_hint.upper() in DESTINATIONS:
        countries = [posting.feed.country_hint.upper()]
    return countries


def _content(posting: RawPosting) -> dict:
    return {
        "title": posting.title[:300],
        "normalized_title": normalize_title(posting.title),
        "location_text": posting.location_text,
        "remote": posting.remote,
        "employment_type": posting.employment_type,
        "description_html": posting.description_html,
        "description_text": posting.description_text,
        "apply_url": posting.apply_url or posting.listing_url,
        "apply_domain": domain_of(posting.apply_url or posting.listing_url),
        "posted_at": posting.posted_at,
        "last_seen_at": posting.last_seen_at,
    }


def _salary(posting: RawPosting) -> dict:
    return {
        "salary_min": posting.salary_min,
        "salary_max": posting.salary_max,
        "salary_currency": posting.salary_currency,
        "salary_period": posting.salary_period,
        "salary_is_estimate": posting.salary_is_estimate,
    }


def _employer(name: str, country: str) -> Employer:
    employer, _ = Employer.objects.get_or_create(
        normalized_name=normalize_name(name), country=country, defaults={"name": name[:200]}
    )
    return employer


def _job_key(posting: RawPosting, country: str) -> str:
    return canonical_key(posting.company, country, posting.title, posting.location_text.split(",")[0])


def _upsert(posting: RawPosting, country: str, employer: Employer) -> Job:
    key = _job_key(posting, country)
    content = _content(posting)
    job, created = Job.objects.get_or_create(
        canonical_key=key,
        defaults={
            **content,
            **_salary(posting),
            "employer": employer,
            "country": country,
            "first_seen_at": posting.first_seen_at,
        },
    )
    if not created:
        updates = dict(content)
        # A stated salary beats a job board's estimate, whichever arrived last.
        if posting.salary_min is not None and (
            not posting.salary_is_estimate or job.salary_min is None or job.salary_is_estimate
        ):
            updates.update(_salary(posting))
        if job.last_seen_at and posting.last_seen_at < job.last_seen_at:
            updates["last_seen_at"] = job.last_seen_at
        Job.objects.filter(pk=job.pk).update(updated_at=timezone.now(), **updates)
    JobSource.objects.get_or_create(job=job, posting=posting)
    return job


def _sync_open_state(job_id) -> None:
    """A job is open while any of its postings is; closed when all are."""
    now = timezone.now()
    any_open = JobSource.objects.filter(job_id=job_id, posting__closed_at__isnull=True).exists()
    if any_open:
        Job.objects.filter(pk=job_id, closed_at__isnull=False).update(closed_at=None, updated_at=now)
    else:
        Job.objects.filter(pk=job_id, closed_at__isnull=True).update(
            closed_at=now, visible=False, updated_at=now
        )


def enqueue_verify(job_id) -> None:
    enqueue("jobs.verify", {"job_id": str(job_id)}, coalesce_key=f"jobs.verify:{job_id}", subject=str(job_id))


def process_postings(posting_ids: list) -> dict:
    job_ids = set()
    postings = list(RawPosting.objects.filter(pk__in=posting_ids).select_related("feed"))
    # Rows are created in sorted key order (employers, then jobs), so two
    # polls carrying overlapping postings take their locks in the same order
    # and never deadlock.
    work = sorted(
        (
            (_job_key(posting, country), posting, country)
            for posting in postings
            if posting.closed_at is None
            for country in _countries(posting)
        ),
        key=lambda item: item[0],
    )
    with transaction.atomic():
        employers = {}
        for name_key in sorted({(normalize_name(posting.company), country) for _, posting, country in work}):
            posting = next(p for _, p, c in work if (normalize_name(p.company), c) == name_key)
            employers[name_key] = _employer(posting.company, name_key[1])
        for _, posting, country in work:
            job_ids.add(_upsert(posting, country, employers[(normalize_name(posting.company), country)]).pk)
        for posting in postings:
            job_ids.update(JobSource.objects.filter(posting=posting).values_list("job_id", flat=True))
        for job_id in sorted(job_ids, key=str):
            _sync_open_state(job_id)
            enqueue_verify(job_id)
    return {"postings": len(posting_ids), "jobs": len(job_ids)}


# ---------------------------------------------------------------------------
# Verification
# ---------------------------------------------------------------------------


def registry_due(employer: Employer) -> bool:
    return (
        employer.registry_checked_at is None
        or employer.registry_checked_at < timezone.now() - REGISTRY_RECHECK
    )


def record_registration(employer_id, registration) -> str:
    Employer.objects.filter(pk=employer_id).update(
        registry_status=registration.status,
        registry_name=registration.name,
        registry_number=registration.number,
        registry_checked_at=timezone.now(),
        updated_at=timezone.now(),
    )
    return registration.status


def is_visible(job: Job, score: int | None) -> bool:
    return (
        score is not None
        and score >= checks.VISIBLE_AT
        and job.closed_at is None
        and not job.hidden_by_moderator
        and not job.employer.is_blocked
    )


def store_checks(job_id) -> dict:
    """Run the five checks and store them with the score, in one transaction."""
    with transaction.atomic():
        job = Job.objects.select_for_update(of=("self",)).select_related("employer").filter(pk=job_id).first()
        if job is None:
            return {"outcome": "gone"}
        results = [check(job) for check in checks.CHECKS]
        now = timezone.now()
        for result in results:
            JobCheck.objects.update_or_create(
                job=job,
                kind=result.check,
                defaults={
                    "outcome": result.outcome,
                    "points": result.points,
                    "max_points": checks.WEIGHTS[result.check],
                    "evidence": result.evidence,
                    "source_url": result.source_url,
                    "checked_at": now,
                },
            )
        total = checks.score(results)
        Job.objects.filter(pk=job.pk).update(
            trust_score=total,
            trust_band=checks.band(total),
            checked_at=now,
            visible=is_visible(job, total),
            updated_at=now,
        )
    return {"score": total, "band": checks.band(total), "visible": is_visible(job, total)}


def reverify(jobs) -> int:
    """Queue open jobs for re-checking (after a register import or moderation)."""
    count = 0
    for job_id in jobs.filter(closed_at__isnull=True).values_list("pk", flat=True).iterator():
        enqueue_verify(job_id)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Moderation (US-507)
# ---------------------------------------------------------------------------


def set_job_hidden(job: Job, hidden: bool, note: str = "") -> Job:
    with transaction.atomic():
        job = Job.objects.select_for_update(of=("self",)).select_related("employer").get(pk=job.pk)
        job.hidden_by_moderator = hidden
        job.moderation_note = note
        job.visible = is_visible(job, job.trust_score)
        job.save(update_fields=["hidden_by_moderator", "moderation_note", "visible", "updated_at"])
    return job


def update_employer(employer: Employer, **changes) -> Employer:
    """Block or unblock, or record the employer's own domain; re-check its jobs."""
    with transaction.atomic():
        employer = Employer.objects.select_for_update().get(pk=employer.pk)
        for field, value in changes.items():
            setattr(employer, field, value)
        employer.save()
        if employer.is_blocked:
            employer.jobs.update(visible=False, updated_at=timezone.now())
        reverify(employer.jobs.all())
    return employer


# ---------------------------------------------------------------------------
# Sponsor registers
# ---------------------------------------------------------------------------


def import_register(register: str, rows: list[dict], source) -> dict:
    """Replace one register's rows atomically, then re-check the jobs it covers.

    ``rows``: dicts with ``organisation_name`` and optionally ``town``,
    ``rating`` and ``routes``. Readers see the old register or the new one,
    never a half-imported mix.
    """
    now = timezone.now()
    recheck_after = now + timedelta(days=source.freshness_days)
    entries = []
    seen = set()
    for row in rows:
        name = (row.get("organisation_name") or "").strip()
        normalized = normalize_name(name)
        routes = row.get("routes") or []
        key = (normalized, (row.get("town") or "").strip().lower())
        if not normalized or key in seen:
            continue
        seen.add(key)
        entries.append(
            SponsorRegisterEntry(
                register=register,
                organisation_name=name[:300],
                normalized_name=normalized,
                town=(row.get("town") or "").strip()[:120],
                rating=(row.get("rating") or "").strip()[:80],
                routes=routes if isinstance(routes, list) else [routes],
                source=source,
                verified_at=now,
                recheck_after=recheck_after,
            )
        )
    countries = [country for country, code in SponsorRegisterEntry.FOR_COUNTRY.items() if code == register]
    with transaction.atomic():
        removed, _ = SponsorRegisterEntry.objects.filter(register=register).delete()
        SponsorRegisterEntry.objects.bulk_create(entries, batch_size=2000)
        requeued = reverify(Job.objects.filter(country__in=countries))
    return {"imported": len(entries), "replaced": removed, "requeued": requeued}


def listing_queryset(country: str | None = None, *, include_caution: bool = False):
    jobs = Job.objects.select_related("employer").filter(
        closed_at__isnull=True, employer__is_blocked=False, hidden_by_moderator=False
    )
    if include_caution:
        jobs = jobs.filter(Q(visible=True) | Q(trust_band=Job.Band.CAUTION))
    else:
        jobs = jobs.filter(visible=True)
    if country:
        jobs = jobs.filter(country=country)
    return jobs
