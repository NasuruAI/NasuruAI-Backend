"""Offer checks and scam reports: the writes behind M2-9 and M2-10.

Reports are "independent" by construction: one per person per job (and per
checked offer), enforced by unique indexes. The third independent report on a
job hides it until staff review it (US-205). Counting and hiding happen under
a lock on the job, so three reports arriving at once hide it exactly once.
"""

from __future__ import annotations

import hashlib
import io
from xml.sax.saxutils import escape

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.utils import timezone
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer

from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.candidates.models import CandidateDocument
from apps.core import llm
from apps.taskq.api import enqueue

from . import domains, offers, services
from .models import Job, OfferCheck, ScamReport
from .normalize import normalize_name

HIDE_AFTER_REPORTS = 3
AUTO_HIDE_NOTE = "Hidden after 3 independent scam reports; awaiting review."


class ScamError(Exception):
    code = "scam_error"


class OfferRejected(ScamError):
    code = "offer_rejected"


class ReportRejected(ScamError):
    code = "report_rejected"


# ---------------------------------------------------------------------------
# Offer checks
# ---------------------------------------------------------------------------


def start_offer_check(candidate, *, text: str = "", upload=None, owner=None) -> OfferCheck:
    text = (text or "").strip()
    if not text and upload is None:
        raise OfferRejected("Paste the offer, or upload it as a PDF or a screenshot.")
    if len(text) > offers.MAX_TEXT:
        raise OfferRejected(
            f"That's longer than we can check ({offers.MAX_TEXT:,} characters). Paste the offer itself."
        )
    content, content_type = b"", ""
    if upload is not None:
        if not llm.is_enabled():
            raise OfferRejected(
                "Reading files isn't available right now. Paste the text of the offer instead."
            )
        if upload.size > candidate_services.MAX_UPLOAD_BYTES:
            raise OfferRejected(f"This file is {upload.size / 1024 / 1024:.1f} MB. The limit is 15 MB.")
        content = upload.read()
        content_type = candidate_services.sniff(content[:16]) or ""
        if not content_type:
            raise OfferRejected("Upload a PDF, JPG or PNG.")

    check = OfferCheck(candidate=candidate, text=text, content_type=content_type)
    if content:
        name = f"offer-{hashlib.sha256(content).hexdigest()[:12]}.{content_type.split('/')[1]}"
        vault.save(check.file, name, candidate, content)
    with transaction.atomic():
        check.save()
        enqueued = enqueue(
            "jobs.check_offer",
            {"offer_check_id": str(check.pk)},
            singleflight_key=f"jobs.check_offer:{check.pk}",
            owner=owner,
            subject=f"candidate:{candidate.pk}",
        )
        check.task_id = enqueued.id
        check.save(update_fields=["task_id"])
    return check


def start_public_offer_check(text: str) -> OfferCheck:
    """An anonymous, text-only offer check for the public free tool (web.md §3,
    "limited anonymous use"). No candidate, no file: a file would need the vault,
    which is bound to a candidate, so uploads stay a signed-in feature. Everything
    else — the model reading and the plain-rule checks — runs exactly as it does
    for a candidate's check."""
    text = (text or "").strip()
    if not text:
        raise OfferRejected("Paste the offer to check it.")
    if len(text) > offers.MAX_TEXT:
        raise OfferRejected(
            f"That's longer than we can check ({offers.MAX_TEXT:,} characters). Paste the offer itself."
        )
    check = OfferCheck(candidate=None, text=text)
    with transaction.atomic():
        check.save()
        enqueued = enqueue(
            "jobs.check_offer",
            {"offer_check_id": str(check.pk)},
            singleflight_key=f"jobs.check_offer:{check.pk}",
            subject=f"offer-check:{check.pk}",
        )
        check.task_id = enqueued.id
        check.save(update_fields=["task_id"])
    return check


def complete_offer_check(check_id, facts: dict, results: list[dict], verdict: str) -> str:
    employer = offers.matching_employer(facts)
    OfferCheck.objects.filter(pk=check_id).update(
        status=OfferCheck.Status.DONE,
        verdict=verdict,
        extracted=facts,
        results=results,
        employer=employer,
        completed_at=timezone.now(),
        error="",
        updated_at=timezone.now(),
    )
    return verdict


def fail_offer_check(check_id, reason: str) -> str:
    OfferCheck.objects.filter(pk=check_id).update(
        status=OfferCheck.Status.FAILED,
        error=reason[:300],
        completed_at=timezone.now(),
        updated_at=timezone.now(),
    )
    return "failed"


def _offer_pdf(check: OfferCheck) -> bytes:
    """Pasted text as a plain PDF. ``invariant`` keeps the bytes the same for
    the same offer, so saving twice finds the first copy."""
    styles = getSampleStyleSheet()
    facts = check.extracted or {}
    heading = " at ".join(part for part in [facts.get("job_title"), facts.get("company_name")] if part)
    story = [
        Paragraph(escape(heading or "Job offer"), styles["Title"]),
        Paragraph(f"Pasted into Nasuru's offer checker on {check.created_at:%d %B %Y}.", styles["Italic"]),
        Spacer(1, 6 * mm),
    ]
    for block in check.text.split("\n\n"):
        story.append(Paragraph(escape(block).replace("\n", "<br/>"), styles["BodyText"]))
    buffer = io.BytesIO()
    SimpleDocTemplate(buffer, pagesize=A4, title=heading or "Job offer", invariant=1).build(story)
    return buffer.getvalue()


def save_offer_to_documents(check: OfferCheck, *, owner=None, keep_anyway: bool = False):
    """Keep a checked offer in the candidate's documents, as an offer letter.

    Offers that didn't pass need ``keep_anyway``: a scam's letter kept "as
    evidence" shouldn't look like a real offer by accident."""
    if check.status != OfferCheck.Status.DONE:
        raise OfferRejected("Wait for the check to finish first.")
    if check.verdict != OfferCheck.Verdict.GENUINE and not keep_anyway:
        raise OfferRejected(
            "This offer didn't pass our checks. Save it anyway only if you want a record of it."
        )
    candidate = check.candidate
    if candidate is None:
        # Only a candidate's own check reaches here; an anonymous public check
        # has no account (and no vault) to keep the letter in.
        raise OfferRejected("Sign in to keep a copy of this offer.")
    if check.file:
        content = vault.read(check.file, candidate)
        name = f"offer-letter.{(check.content_type or 'application/pdf').split('/')[1]}"
    else:
        content, name = _offer_pdf(check), "offer-letter.pdf"
    upload = SimpleUploadedFile(name, content, content_type=check.content_type or "application/pdf")
    try:
        added = candidate_services.add_document(
            candidate, upload, CandidateDocument.Kind.OFFER_LETTER, owner=owner
        )
    except candidate_services.UploadRejected as exc:
        raise OfferRejected(str(exc)) from exc
    document = added.document
    if added.created and not document.label:
        company = (check.extracted or {}).get("company_name")
        document.label = (f"Offer from {company}" if company else "Job offer")[:120]
        document.save(update_fields=["label", "updated_at"])
    if check.saved_document_id != document.pk:
        check.saved_document = document
        check.save(update_fields=["saved_document", "updated_at"])
    return added


def delete_offer_check(check: OfferCheck) -> None:
    """The candidate's own record; its file goes with it. Reports made from it
    stay (with their own copy of the company and domain) for staff."""
    if check.file:
        check.file.delete(save=False)
    check.delete()


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def _sender_domain(facts: dict) -> str:
    for domain in [*facts.get("sender_domains", []), *facts.get("websites", [])]:
        if domain not in domains.FREE_MAIL:
            return domains.registrable(domain)
    return ""


def report_job(
    reporter, job: Job, *, details: str = "", anonymous: bool = True, consent_to_publish: bool = False
):
    """Returns ``(report, created)``. Reporting the same job twice is one report."""
    with transaction.atomic():
        job = Job.objects.select_for_update(of=("self",)).select_related("employer").get(pk=job.pk)
        try:
            with transaction.atomic():
                report = ScamReport.objects.create(
                    reporter=reporter,
                    job=job,
                    employer=job.employer,
                    company_name=job.employer.name,
                    normalized_company=job.employer.normalized_name,
                    details=details[:5000],
                    anonymous=anonymous,
                    consent_to_publish=consent_to_publish,
                )
        except IntegrityError:
            return ScamReport.objects.get(reporter=reporter, job=job), False
        open_reporters = (
            job.reports.filter(status=ScamReport.Status.OPEN)
            .exclude(reporter=None)
            .values("reporter")
            .distinct()
            .count()
        )
        if open_reporters >= HIDE_AFTER_REPORTS and not job.hidden_by_moderator:
            services.set_job_hidden(job, True, AUTO_HIDE_NOTE)
    return report, True


def report_offer(
    reporter,
    check: OfferCheck,
    *,
    details: str = "",
    anonymous: bool = True,
    consent_to_publish: bool = False,
):
    if check.status != OfferCheck.Status.DONE:
        raise ReportRejected("Wait for the check to finish before reporting it.")
    facts = check.extracted or {}
    name = facts.get("company_name") or ""
    domain = _sender_domain(facts)
    if not name and not domain:
        raise ReportRejected(
            "This offer names no company or website, so there's nothing we could list. Report it to the EFCC."
        )
    try:
        with transaction.atomic():
            report = ScamReport.objects.create(
                reporter=reporter,
                offer_check=check,
                employer=check.employer,
                company_name=name[:200],
                normalized_company=normalize_name(name) if name else "",
                sender_domain=domain,
                details=details[:5000],
                anonymous=anonymous,
                consent_to_publish=consent_to_publish,
            )
    except IntegrityError:
        return ScamReport.objects.get(reporter=reporter, offer_check=check), False
    return report, True


def review(
    report: ScamReport,
    reviewer,
    *,
    confirm: bool,
    note: str = "",
    public_summary: str = "",
    publish: bool = False,
):
    """Confirm or dismiss. Confirming blocks the employer and hides the job;
    publishing needs the reporter's consent and a summary written by staff."""
    if publish and not confirm:
        raise ReportRejected("Only a confirmed scam can go on the public list.")
    if publish and not report.consent_to_publish:
        raise ReportRejected("The reporter didn't agree to the public list.")
    if publish and not public_summary.strip():
        raise ReportRejected("Write the public summary before publishing.")
    now = timezone.now()
    with transaction.atomic():
        report = ScamReport.objects.select_for_update().get(pk=report.pk)
        report.status = ScamReport.Status.CONFIRMED if confirm else ScamReport.Status.DISMISSED
        report.reviewed_by, report.reviewed_at, report.review_note = reviewer, now, note
        report.public_summary = public_summary.strip()[:300]
        report.published = bool(publish)
        report.save()
        if confirm:
            if report.employer is not None:
                services.update_employer(
                    report.employer, is_blocked=True, moderation_note=f"Confirmed scam: {note}"[:2000]
                )
            if report.job is not None:
                services.set_job_hidden(report.job, True, f"Confirmed scam report {report.pk}.")
                report.job.reports.filter(status=ScamReport.Status.OPEN).update(
                    status=ScamReport.Status.CONFIRMED,
                    reviewed_by=reviewer,
                    reviewed_at=now,
                    review_note=f"Closed with report {report.pk}.",
                    updated_at=now,
                )
        elif report.job_id:
            job = Job.objects.get(pk=report.job_id)
            still_open = job.reports.filter(
                status__in=[ScamReport.Status.OPEN, ScamReport.Status.CONFIRMED]
            ).exists()
            if job.hidden_by_moderator and job.moderation_note == AUTO_HIDE_NOTE and not still_open:
                services.set_job_hidden(job, False, "")
    return report


def public_list():
    """Confirmed scams the reporters agreed to publish: one row per company and
    domain, newest first. Nothing about who reported them."""
    rows, seen = [], set()
    reports = ScamReport.objects.filter(published=True).order_by("-reviewed_at")
    for report in reports:
        key = (report.normalized_company, report.sender_domain)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "company_name": report.company_name,
                "sender_domain": report.sender_domain,
                "summary": report.public_summary,
                "confirmed_at": report.reviewed_at,
            }
        )
    return rows
