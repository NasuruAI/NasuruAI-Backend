"""The offer and CoS checker (PRD M2-9, US-203).

A candidate pastes an offer (often from WhatsApp) or uploads a PDF or
screenshot. We read who it claims to be from, then check what can be checked:

=================  ==========================================================
known_scam         Our confirmed scam reports and blocked employers
sponsor_register   The official sponsor register for the country
company_registry   The company register (Companies House for the UK)
fee_requested      Any payment asked of the candidate
sender_domain      Free webmail, a domain under six months old, or not the company's own
promises           "Visa guaranteed", moving the conversation to WhatsApp or Telegram
=================  ==========================================================

The model only *reads* the offer. Red flags are also found by plain rules, and
the model can add a red flag but never remove one the rules found. The verdict
is computed from the checks, never by the model:

* **Likely scam**: a confirmed scam, a fee asked for, or two or more failed checks.
* **Looks genuine**: no failed check, the sponsor register confirms the
  employer, and the sender's domain is established.
* **Caution**: everything else — we say what we could not confirm.
"""

from __future__ import annotations

import re
from operator import attrgetter
from typing import Literal

from django.db.models import Q
from django.utils import timezone
from pydantic import BaseModel, ConfigDict

from apps.candidates import vault
from apps.candidates.models import DESTINATIONS
from apps.core import document_text, llm
from apps.ingestion import http as ingest_http
from apps.sources.models import Fact

from . import checks, domains, registry
from .models import Employer, OfferCheck, ScamReport, SponsorRegisterEntry
from .normalize import domain_of, normalize_name, same_organisation

PURPOSE = "jobs.read_offer"
MAX_TEXT = 20000

Outcome = Literal["pass", "fail", "unknown"]

LABELS = {
    "known_scam": "Not a reported scam",
    "sponsor_register": "Employer can sponsor",
    "company_registry": "Company is registered and active",
    "fee_requested": "No payment asked of you",
    "sender_domain": "Sent from the company's own, established domain",
    "promises": "No visa guarantees or off-platform contact",
}


class OfferExtract(BaseModel):
    """What the offer says. Every field optional: offers are messy."""

    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    is_job_offer: bool = False
    company_name: str | None = None
    company_country: str | None = None
    job_title: str | None = None
    salary_amount: float | None = None
    salary_currency: str | None = None
    salary_period: Literal["year", "month", "week", "day", "hour"] | None = None
    sender_emails: list[str] = []
    websites: list[str] = []
    cos_reference: str | None = None
    fee_requested: bool = False
    fee_excerpt: str | None = None
    visa_guaranteed: bool = False
    off_platform_contact: bool = False
    red_flags: list[str] = []


SYSTEM_PROMPT = """You read job offers and Certificate of Sponsorship (CoS) documents that Nigerians and other Africans receive, often forwarded from WhatsApp, for Nasuru AI's scam checker.

Report only what the text or document states. Never guess a company or a country that isn't there.

- company_name: the employer the offer claims to be from, exactly as written. Not the recruiter or agency unless no employer is named.
- company_country: the two-letter ISO code of the country where the job is, only if stated or clear from a named city.
- sender_emails: every email address in the text. websites: every web address.
- cos_reference: a Certificate of Sponsorship reference number, only if one is written.
- fee_requested: true if the candidate is asked to pay anything at all (processing, visa, CoS, training, medical, flight, deposit, "refundable" fees included). fee_excerpt: the exact words asking for payment, under 200 characters.
- visa_guaranteed: true if the text promises or guarantees a visa, approval or a job.
- off_platform_contact: true if the candidate is told to continue on WhatsApp, Telegram or another chat app, or to contact a personal phone number instead of a company channel.
- red_flags: other short warning signs you can see in the text (for example urgency, requests for passport copies before any interview, spelling of the company name that differs from the real one). At most 8.
- is_job_offer: false if this is not a job offer, recruitment message or CoS at all."""

_EMAIL = re.compile(r"[\w.+-]+@([\w-]+(?:\.[\w-]+)+)", re.I)
_URL = re.compile(r"\b(?:https?://)?(?:www\.)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:/\S*)?", re.I)


# ---------------------------------------------------------------------------
# Reading the offer
# ---------------------------------------------------------------------------


def _offer_text(check: OfferCheck) -> str:
    """The offer as text: the text layer of any uploaded file, plus pasted text.

    The file never goes to the model — only its text does, which costs a fraction
    of the tokens. A photo or scan with no text layer contributes nothing here.
    """
    parts: list[str] = []
    if check.file:
        extracted = document_text.extract_text(vault.read(check.file, check.candidate), check.content_type)
        if extracted.has_text:
            parts.append(f"<offer>\n{extracted.as_prompt()}\n</offer>")
    if check.text:
        parts.append(f"<offer>\n{check.text}\n</offer>")
    return "\n\n".join(parts)


def read_with_model(check: OfferCheck) -> dict | None:
    """The model's reading, or ``None`` when no model is configured or there is
    no readable text (e.g. a photo with no text layer and nothing pasted)."""
    if not llm.is_enabled():
        return None
    body = _offer_text(check)
    if not body.strip():
        return None
    parsed = llm.structured(
        OfferExtract,
        tier="extract",
        purpose=PURPOSE,
        system=SYSTEM_PROMPT,
        prompt=f"{body}\n\nRead this offer and report what it states.",
        max_tokens=2000,
        subject=f"candidate:{check.candidate_id}" if check.candidate_id else f"offer-check:{check.pk}",
    )
    return parsed.model_dump(mode="json")


def rule_signals(text: str) -> dict:
    labels = set(checks.red_flags(text))
    emails = sorted({m.group(0).lower() for m in _EMAIL.finditer(text)})
    # Scan for web addresses with the emails removed, or "acme.hr@gmail.com"
    # would yield the "domain" acme.hr.
    sites = sorted({m.group(1).lower() for m in _URL.finditer(_EMAIL.sub(" ", text))})
    return {
        "fee_excerpts": checks.fee_requests(text),
        "visa_guaranteed": "promises a visa" in labels,
        "off_platform_contact": "moves contact to WhatsApp or Telegram" in labels,
        "sender_emails": emails,
        "websites": [site for site in sites if "." in site and not site.replace(".", "").isdigit()],
    }


def merge(model: dict | None, rules: dict) -> dict:
    """One reading: rules can't be overruled, the model fills in what rules can't read."""
    model = model or {}
    country = (model.get("company_country") or "").upper()[:2]
    emails = sorted(
        {*rules["sender_emails"], *(e.strip().lower() for e in model.get("sender_emails") or [] if "@" in e)}
    )[:10]
    sites = sorted({*rules["websites"], *(domain_of(w) for w in model.get("websites") or [] if w)} - {""})[
        :10
    ]
    fee_excerpts = list(rules["fee_excerpts"])
    if model.get("fee_requested"):
        fee_excerpts.append((model.get("fee_excerpt") or "asks for a payment")[:200])
    return {
        "read_by_model": bool(model),
        "is_job_offer": model.get("is_job_offer", True) if model else True,
        "company_name": (model.get("company_name") or "")[:200],
        "company_country": country if len(country) == 2 else "",
        "job_title": (model.get("job_title") or "")[:200],
        "salary_amount": model.get("salary_amount"),
        "salary_currency": (model.get("salary_currency") or "")[:3].upper(),
        "salary_period": model.get("salary_period") or "",
        "sender_emails": emails,
        "sender_domains": sorted({email.split("@")[1] for email in emails}),
        "websites": sites,
        "cos_reference": (model.get("cos_reference") or "")[:40],
        "fee_excerpts": list(dict.fromkeys(fee_excerpts))[:5],
        "visa_guaranteed": rules["visa_guaranteed"] or bool(model.get("visa_guaranteed")),
        "off_platform_contact": rules["off_platform_contact"] or bool(model.get("off_platform_contact")),
        "red_flags": [str(flag)[:200] for flag in (model.get("red_flags") or [])][:8],
    }


# ---------------------------------------------------------------------------
# The checks
# ---------------------------------------------------------------------------


def _result(check: str, outcome: Outcome, evidence: str, source_url: str = "") -> dict:
    return {
        "check": check,
        "label": LABELS[check],
        "outcome": outcome,
        "evidence": evidence,
        "source_url": source_url,
    }


def check_known_scam(facts: dict) -> dict:
    name = normalize_name(facts["company_name"]) if facts["company_name"] else ""
    domains_seen = {domains.registrable(d) for d in [*facts["sender_domains"], *facts["websites"]]}
    if not name and not domains_seen:
        return _result(
            "known_scam", "unknown", "The offer names no company, email or website we can look up."
        )
    confirmed = ScamReport.objects.filter(status=ScamReport.Status.CONFIRMED)
    match = Q()
    if name:
        match |= Q(normalized_company=name)
    if domains_seen:
        match |= Q(sender_domain__in=domains_seen)
    report = confirmed.filter(match).order_by("-reviewed_at").first()
    if report is not None:
        when = f" on {report.reviewed_at:%d %b %Y}" if report.reviewed_at else ""
        return _result("known_scam", "fail", f"Reported to us and confirmed as a scam{when}.")
    if name and Employer.objects.filter(normalized_name=name, is_blocked=True).exists():
        return _result("known_scam", "fail", "This company is on our confirmed-scam list.")
    return _result("known_scam", "pass", "Not on our list of confirmed scams.")


def check_sponsor(facts: dict) -> dict:
    name = normalize_name(facts["company_name"]) if facts["company_name"] else ""
    if not name:
        return _result(
            "sponsor_register",
            "unknown",
            "The offer doesn't name the employer, so we can't check a register.",
        )
    country = facts["company_country"]
    if country in checks.NO_LICENCE_NEEDED:
        return _result("sponsor_register", "pass", checks.NO_LICENCE_NEEDED[country])
    registers = (
        [SponsorRegisterEntry.FOR_COUNTRY[country]]
        if country in SponsorRegisterEntry.FOR_COUNTRY
        else list(SponsorRegisterEntry.FOR_COUNTRY.values())
    )
    loaded = [r for r in registers if SponsorRegisterEntry.objects.filter(register=r).exists()]
    if not loaded:
        return _result(
            "sponsor_register", "unknown", "We don't hold the sponsor register for this country yet."
        )
    entry = (
        SponsorRegisterEntry.objects.select_related("source")
        .filter(register__in=loaded, normalized_name=name)
        .first()
    )
    if entry is None:
        where = (
            SponsorRegisterEntry.Register(loaded[0]).label
            if len(loaded) == 1
            else "any sponsor register we hold"
        )
        sample = SponsorRegisterEntry.objects.filter(register=loaded[0]).select_related("source").first()
        source = sample.source.url if sample is not None else ""
        return _result(
            "sponsor_register",
            "fail",
            f"“{facts['company_name']}” is not on the {where}. An employer must be licensed to sponsor a visa.",
            source,
        )
    if (
        entry.register == SponsorRegisterEntry.Register.UK_WORKERS
        and entry.routes
        and not any("skilled worker" in route.lower() for route in entry.routes)
    ):
        return _result(
            "sponsor_register", "unknown", f"Licensed only for {', '.join(entry.routes)}.", entry.source.url
        )
    rating = f" ({entry.rating})" if entry.rating else ""
    return _result(
        "sponsor_register", "pass", f"On the {entry.get_register_display()}{rating}.", entry.source.url
    )


def check_registry(facts: dict) -> dict:
    name, country = facts["company_name"], facts["company_country"]
    if not name:
        return _result("company_registry", "unknown", "The offer doesn't name the company.")
    if registry.enabled_for(country):
        try:
            found = registry.lookup(name, country)
        except ingest_http.SourceFailed:
            found = None
        if found is not None:
            if found.status == "active":
                return _result(
                    "company_registry",
                    "pass",
                    f"Active on Companies House ({found.name}, {found.number}).",
                    "https://find-and-update.company-information.service.gov.uk/",
                )
            if found.status == "inactive":
                return _result(
                    "company_registry", "fail", f"{found.name} is dissolved or inactive on Companies House."
                )
            return _result("company_registry", "fail", f"No company called “{name}” on Companies House.")
    employer = (
        Employer.objects.filter(normalized_name=normalize_name(name))
        .exclude(registry_status=Employer.RegistryStatus.UNKNOWN)
        .first()
    )
    if employer is not None and employer.registry_status == Employer.RegistryStatus.ACTIVE:
        return _result(
            "company_registry", "pass", f"Active on the company register ({employer.registry_name})."
        )
    if employer is not None and employer.registry_status == Employer.RegistryStatus.INACTIVE:
        return _result(
            "company_registry", "fail", "The company register shows this company as dissolved or inactive."
        )
    return _result("company_registry", "unknown", "We couldn't check the company register for this country.")


def check_fee(facts: dict) -> dict:
    if facts["fee_excerpts"]:
        quoted = "; ".join(f"“{excerpt}”" for excerpt in facts["fee_excerpts"][:2])
        return _result(
            "fee_requested",
            "fail",
            f"The offer asks you to pay: {quoted}. Genuine employers don't charge for a job, a CoS or sponsorship; "
            "UK sponsors may not pass sponsorship costs on to you.",
        )
    return _result("fee_requested", "pass", "No payment is asked of you.")


def _known_domain(facts: dict) -> str:
    name = normalize_name(facts["company_name"]) if facts["company_name"] else ""
    if not name:
        return ""
    return (
        Employer.objects.filter(normalized_name=name)
        .exclude(domain="")
        .values_list("domain", flat=True)
        .first()
        or ""
    )


def check_sender_domain(facts: dict) -> dict:
    senders = facts["sender_domains"]
    if not senders and not facts["websites"]:
        return _result(
            "sender_domain", "unknown", "There's no sender email or website in the offer to check."
        )
    free = [domain for domain in senders if domain in domains.FREE_MAIL]
    if free:
        return _result("sender_domain", "fail", f"Sent from a free {free[0]} address, not a company email.")
    company_domain = _known_domain(facts)
    candidates = senders or facts["websites"]
    if company_domain:
        stray = [d for d in candidates if not same_organisation(domains.registrable(d), company_domain)]
        if stray:
            return _result(
                "sender_domain",
                "fail",
                f"The company's own domain is {company_domain}; this came from {stray[0]}.",
            )
    now = timezone.now()
    lookups = [domains.lookup(domain) for domain in candidates[:3]]
    for record in lookups:
        if record.status == record.Status.NOT_FOUND:
            return _result("sender_domain", "fail", f"{record.domain} isn't a registered domain.")
        if record.registered_at and now - record.registered_at < domains.YOUNG:
            days = (now - record.registered_at).days
            return _result(
                "sender_domain",
                "fail",
                f"{record.domain} was registered on {record.registered_at:%d %b %Y}, only {days} days ago.",
                f"https://rdap.org/domain/{record.domain}",
            )
    dated = [record for record in lookups if record.registered_at]
    if dated and len(dated) == len(lookups):
        oldest = min(dated, key=attrgetter("registered_at"))
        return _result(
            "sender_domain",
            "pass",
            f"{oldest.domain} has been registered since {oldest.registered_at:%B %Y}.",
            f"https://rdap.org/domain/{oldest.domain}",
        )
    return _result("sender_domain", "unknown", "We couldn't find when the sender's domain was registered.")


def check_promises(facts: dict) -> dict:
    found = []
    if facts["visa_guaranteed"]:
        found.append("promises a visa (no employer or agent can guarantee one)")
    if facts["off_platform_contact"]:
        found.append("moves the conversation to WhatsApp, Telegram or a personal number")
    if found:
        return _result("promises", "fail", "The offer " + " and ".join(found) + ".")
    if facts["red_flags"]:
        return _result(
            "promises", "unknown", "Worth a second look: " + "; ".join(facts["red_flags"][:3]) + "."
        )
    return _result("promises", "pass", "No visa guarantee and no request to move to a chat app.")


CHECKS = (check_known_scam, check_sponsor, check_registry, check_fee, check_sender_domain, check_promises)


def verdict(results: list[dict]) -> str:
    outcome = {result["check"]: result["outcome"] for result in results}
    fails = [check for check, value in outcome.items() if value == "fail"]
    if outcome.get("known_scam") == "fail" or outcome.get("fee_requested") == "fail" or len(fails) >= 2:
        return OfferCheck.Verdict.SCAM
    if not fails and outcome.get("sponsor_register") == "pass" and outcome.get("sender_domain") == "pass":
        return OfferCheck.Verdict.GENUINE
    return OfferCheck.Verdict.CAUTION


def run(facts: dict) -> tuple[list[dict], str]:
    results = [check(facts) for check in CHECKS]
    return results, verdict(results)


# ---------------------------------------------------------------------------
# What to do now (US-203)
# ---------------------------------------------------------------------------

#: Researcher-maintained facts (apps.sources) for where to report; shown only
#: once a researcher has recorded them with their source.
REPORT_FACTS = {"efcc": "scams.report.efcc", "naptip": "scams.report.naptip"}


def next_steps(check: OfferCheck) -> list[dict]:
    if check.verdict == OfferCheck.Verdict.SCAM:
        steps = [{"action": "report_to_us", "label": "Report it to Nasuru (you can stay anonymous)"}]
        facts = {
            fact.key: fact
            for fact in Fact.objects.filter(key__in=REPORT_FACTS.values()).select_related("source")
        }
        for action, key in REPORT_FACTS.items():
            fact = facts.get(key)
            if fact is not None:
                steps.append(
                    {
                        "action": f"report_{action}",
                        "label": fact.label,
                        "value": fact.value,
                        "source_url": fact.source.url,
                    }
                )
        steps.append(
            {"action": "stop_contact", "label": "Don't pay anything or send your passport. Block the sender."}
        )
        return steps
    if check.verdict == OfferCheck.Verdict.CAUTION:
        return [
            {
                "action": "verify_directly",
                "label": "Contact the company through the website on its official register, not the details in the offer.",
            },
            {"action": "never_pay", "label": "Don't pay any fee to secure the job or the visa."},
        ]
    steps = [{"action": "save_to_documents", "label": "Save the offer to your documents"}]
    if check.employer_id:
        steps.append(
            {
                "action": "employer_jobs",
                "label": "See this employer's verified jobs",
                "employer_id": str(check.employer_id),
            }
        )
    return steps


def matching_employer(facts: dict) -> Employer | None:
    if not facts["company_name"]:
        return None
    jobs_country = facts["company_country"] if facts["company_country"] in DESTINATIONS else None
    employers = Employer.objects.filter(
        normalized_name=normalize_name(facts["company_name"]), is_blocked=False
    )
    if jobs_country:
        employers = employers.filter(country=jobs_country)
    return employers.first()
