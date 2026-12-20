"""Written answers and scam signs for application pages on sites Nasuru
doesn't list, asked for from the browser extension.

A listed job gets a full answer pack (its form read from the ATS, the employer
checked). Anywhere else, the extension sends what the page shows: its title,
the posting text and the open questions. The answers are written by the same
grounded writer, from confirmed facts only, with the page text as the job.
The employer hasn't been checked, so every response says so and the
extension shows it.

Charged as one answer pack per page (per candidate, per profile version):
asking again for the same page returns the same answers without a charge.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import urlsplit

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.billing import services as billing
from apps.billing.models import UsageLedger
from apps.jobs import checks as job_checks
from apps.jobs import services as job_services
from apps.taskq.api import enqueue

from . import services
from .extension import find_job
from .models import PageAnswers

MAX_QUESTIONS = 20
JOB_TEXT_LIMIT = 20000

UNCHECKED_NOTICE = (
    "Nasuru hasn't checked this employer. Never pay a fee to apply, and check any offer "
    "with the offer checker before you act on it."
)


def page_key(url: str) -> str:
    parts = urlsplit(url if "://" in url else f"https://{url}")
    host = (parts.hostname or "").lower().removeprefix("www.")
    return f"{host}{parts.path.rstrip('/')}"[:300]


def charge_key(candidate_id, key: str) -> str:
    return f"answer_pack:page:{candidate_id}:{key}"


@dataclass
class PageJob:
    """The page, in the shape the writer reads a job in (title, employer, …)."""

    title: str
    description_text: str
    location_text: str = ""

    @property
    def employer(self):
        class _Employer:
            name = "the employer named on the page"

        return _Employer()


def listed_job(url: str):
    """The Nasuru job behind this page, if we list it and it passed our checks."""
    job = find_job(url)
    if job is None:
        return None
    return job_services.listing_queryset(include_caution=True).filter(pk=job.pk).first()


def check_page(url: str, text: str) -> dict:
    """Scam signs in the page's own words, by the same rules our job checks use."""
    job = listed_job(url)
    flags = job_checks.red_flags(text or "")
    return {
        "checked": job is not None,
        "job": None
        if job is None
        else {
            "id": str(job.pk),
            "title": job.title,
            "employer": job.employer.name,
            "trust_band": job.trust_band,
        },
        "red_flags": flags,
        "notice": "" if job is not None else UNCHECKED_NOTICE,
    }


def request(
    candidate, *, url: str, title: str, job_text: str, questions: list[dict], owner=None
) -> tuple[PageAnswers, bool]:
    """The answers for this page and profile: the existing ones, or new ones
    being written. Raises :class:`billing.QuotaExceeded` early when there's
    clearly no allowance left."""
    candidate.refresh_from_db(fields=["profile_version"])
    key = page_key(url)
    live = PageAnswers.objects.exclude(status=PageAnswers.Status.FAILED)
    existing = live.filter(
        candidate=candidate, page_key=key, profile_version=candidate.profile_version
    ).first()
    if existing is not None:
        return existing, False
    already_paid = UsageLedger.objects.filter(
        meter=services.METER, key=charge_key(candidate.pk, key)[:160], refunded=False
    ).exists()
    if not already_paid:
        meter = billing.entitlements(candidate)["meters"][services.METER]
        if meter["remaining"] == 0:
            raise billing.QuotaExceeded(services.METER, meter["limit"], meter["used"])
    cleaned = [
        {
            "key": str(q.get("key") or index)[:200],
            "label": str(q.get("label") or "")[:1000],
            "max_length": q.get("max_length"),
        }
        for index, q in enumerate(questions[:MAX_QUESTIONS])
        if str(q.get("label") or "").strip()
    ]
    try:
        with transaction.atomic():
            row = PageAnswers.objects.create(
                candidate=candidate,
                page_key=key,
                url=url[:2000],
                page_title=title[:300],
                job_text=job_text[:JOB_TEXT_LIMIT],
                questions=cleaned,
                profile_version=candidate.profile_version,
            )
            enqueued = enqueue(
                "answerpacks.write_page",
                {"page_answers_id": str(row.pk)},
                singleflight_key=f"answerpacks.write_page:{row.pk}",
                owner=owner,
                subject=f"candidate:{candidate.pk}",
            )
            row.task_id = enqueued.id
            row.save(update_fields=["task_id"])
    except IntegrityError:
        return live.get(candidate=candidate, page_key=key, profile_version=candidate.profile_version), False
    return row, True


def finish(row_id, answers: list[dict]) -> str:
    PageAnswers.objects.filter(pk=row_id).update(
        status=PageAnswers.Status.READY,
        answers=answers,
        completed_at=timezone.now(),
        error="",
        error_code="",
        updated_at=timezone.now(),
    )
    return PageAnswers.Status.READY


def fail(row_id, code: str, reason: str, *, refund: bool = False) -> str:
    row = PageAnswers.objects.get(pk=row_id)
    PageAnswers.objects.filter(pk=row_id).update(
        status=PageAnswers.Status.FAILED,
        error=reason[:300],
        error_code=code,
        completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    if refund:
        billing.refund(services.METER, charge_key(row.candidate_id, row.page_key))
    return PageAnswers.Status.FAILED
