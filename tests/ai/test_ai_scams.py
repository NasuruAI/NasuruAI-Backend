"""apps.jobs offer checker and scam reports (M2-9, M2-10): fee rules, verdicts,
the model never overruling the rules, uploads, reports, review and the public list."""

from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from jobs_support import gov_source, make_feed, make_posting, uk_register
from rest_framework.test import APIClient

from apps.core.llm import LlmPermanentError
from apps.ingestion import http as ingest_http
from apps.jobs import checks, domains, offers, scams, services
from apps.jobs.models import DomainRecord, Employer, Job, OfferCheck, ScamReport
from apps.sources.models import Fact
from apps.taskq import api as taskq

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


def _text_pdf(text: str) -> bytes:
    """A real PDF with a text layer, so the in-code text extractor can read it."""
    import io

    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buf.getvalue()


# The offer is read from its text layer in code, so the fixture PDF carries text.
PDF = _text_pdf("Offer of employment from Acme Ltd. We require a CoS fee of 1500 GBP.")

SCAM_TEXT = (
    "Congratulations! You have been selected for a Care Assistant job in London with visa guaranteed. "
    "Kindly pay the processing fee of ₦250,000 to secure your Certificate of Sponsorship. "
    "Send your passport to hr.recruit@gmail.com and chat with us on WhatsApp +44 7700 900000."
)
GENUINE_TEXT = (
    "Dear Chidinma, Acme Ltd is pleased to offer you the role of Data Analyst in London at £45,000 a year. "
    "We will cover your visa fee and the Immigration Skills Charge. "
    "Please reply to talent@acme.co.uk to accept. See https://www.acme.co.uk/careers."
)


@pytest.fixture
def rdap(monkeypatch, settings):
    """A fake RDAP: ``rdap["acme.co.uk"] = datetime`` (registered) or ``None`` (not registered)."""
    settings.INGESTION_RATE_LIMIT_ENABLED = False
    registered = {}
    calls = []

    def get(url, params, headers, timeout):
        domain = url.rsplit("/", 1)[1]
        calls.append(domain)
        if domain not in registered or registered[domain] is None:
            return 404, {}, None
        return (
            200,
            {},
            {"events": [{"eventAction": "registration", "eventDate": registered[domain].isoformat()}]},
        )

    monkeypatch.setattr(ingest_http, "http_get_json", get)
    registered["calls"] = calls
    return registered


@pytest.fixture
def candidate_client(ai_client):
    return ai_client


def old():
    return timezone.now() - timedelta(days=365 * 15)


def check_offer(client, text="", **extra):
    response = client.post(f"{BASE}/checks/offers/", {"text": text, **extra}, format="json")
    assert response.status_code == 202, response.data
    taskq.drain()
    return client.get(f"{BASE}/checks/offers/{response.data['id']}/").data


def outcomes(data):
    return {check["check"]: check["outcome"] for check in data["checks"]}


# --- Fee rules --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "asks"),
    [
        ("We will pay your visa fee.", False),
        ("We cover your visa fee and flights.", False),
        ("Relocation costs are covered by the company, including the visa fee.", False),
        ("Visa fee: paid by us.", False),
        ("You must pay a processing fee of 200 dollars.", True),
        ("Kindly pay the sum of N250,000 for processing.", True),
        ("Our company requires you to pay a fee.", True),
        ("Send the CoS fee to this account.", True),
        ("Salary £45,000 a year.", False),
    ],
)
def test_fee_rules_know_who_is_paying(text, asks):
    assert bool(checks.fee_requests(text)) is asks


def test_a_job_that_pays_the_visa_fee_is_not_a_scam(make_staff):
    services.process_postings(
        [make_posting(make_feed(), description_text="We cover your visa fee and relocation.").pk]
    )
    taskq.drain()
    assert Job.objects.get().checks.get(kind="scam_flags").outcome == "pass"


# --- Verdicts ---------------------------------------------------------------------------------


def test_a_classic_scam_is_called_a_scam_with_what_to_do(candidate_client, rdap):
    source = gov_source("https://www.efcc.gov.ng/", "NG")
    Fact.objects.create(
        key="scams.report.efcc", label="Report to the EFCC", value="https://www.efcc.gov.ng/", source=source
    )
    data = check_offer(candidate_client, SCAM_TEXT)
    assert data["status"] == "done" and data["verdict"] == "scam" and data["verdict_label"] == "Likely scam"
    result = outcomes(data)
    assert (result["fee_requested"], result["sender_domain"], result["promises"]) == ("fail", "fail", "fail")
    assert "gmail.com" in next(c for c in data["checks"] if c["check"] == "sender_domain")["evidence"]
    actions = [step["action"] for step in data["next_steps"]]
    assert actions == ["report_to_us", "report_efcc", "stop_contact"]
    assert rdap["calls"] == []  # a free-mail sender needs no lookup


def test_a_licensed_sponsor_writing_from_its_established_domain_looks_genuine(
    candidate_client, rdap, fake_llm
):
    uk_register("ACME LIMITED")
    rdap["acme.co.uk"] = old()
    fake_llm.script(
        offers.PURPOSE,
        {
            "is_job_offer": True,
            "company_name": "Acme Ltd",
            "company_country": "GB",
            "job_title": "Data Analyst",
            "sender_emails": ["talent@acme.co.uk"],
        },
    )
    data = check_offer(candidate_client, GENUINE_TEXT)
    assert data["verdict"] == "genuine", data["checks"]
    assert outcomes(data) == {
        "known_scam": "pass",
        "sponsor_register": "pass",
        "company_registry": "unknown",
        "fee_requested": "pass",
        "sender_domain": "pass",
        "promises": "pass",
    }
    assert data["next_steps"][0]["action"] == "save_to_documents"
    assert "<offer>" in fake_llm.calls(offers.PURPOSE)[0].messages[0]["content"]


def test_a_young_domain_and_no_licence_make_it_a_scam(candidate_client, rdap, fake_llm):
    uk_register("Someone Else Ltd")
    rdap["acme-careers-uk.com"] = timezone.now() - timedelta(days=30)
    fake_llm.script(offers.PURPOSE, {"company_name": "Acme Ltd", "company_country": "GB"})
    data = check_offer(candidate_client, "Offer from Acme Ltd. Reply to jobs@acme-careers-uk.com")
    result = outcomes(data)
    assert (result["sponsor_register"], result["sender_domain"]) == ("fail", "fail")
    assert "only 30 days ago" in next(c for c in data["checks"] if c["check"] == "sender_domain")["evidence"]
    assert data["verdict"] == "scam"


def test_what_cannot_be_confirmed_is_caution_not_genuine(candidate_client, rdap, fake_llm):
    rdap["acme.co.uk"] = old()
    fake_llm.script(offers.PURPOSE, {"company_name": "Acme Ltd", "company_country": "GB"})
    data = check_offer(candidate_client, GENUINE_TEXT)
    assert outcomes(data)["sponsor_register"] == "unknown"
    assert data["verdict"] == "caution"
    assert [step["action"] for step in data["next_steps"]] == ["verify_directly", "never_pay"]


def test_the_model_cannot_clear_a_red_flag_the_rules_found(candidate_client, rdap, fake_llm):
    fake_llm.script(
        offers.PURPOSE, {"fee_requested": False, "visa_guaranteed": False, "off_platform_contact": False}
    )
    data = check_offer(candidate_client, SCAM_TEXT)
    assert outcomes(data)["fee_requested"] == "fail" and data["verdict"] == "scam"


def test_the_model_can_add_a_red_flag_the_rules_missed(candidate_client, rdap, fake_llm):
    fake_llm.script(
        offers.PURPOSE, {"fee_requested": True, "fee_excerpt": "a small refundable commitment of 300 dollars"}
    )
    data = check_offer(
        candidate_client, "A nice job in Berlin. A small refundable commitment of 300 dollars applies."
    )
    assert outcomes(data)["fee_requested"] == "fail"
    assert (
        "refundable commitment"
        in next(c for c in data["checks"] if c["check"] == "fee_requested")["evidence"]
    )


def test_a_confirmed_scam_domain_is_recognised_next_time(candidate_client, rdap, fake_llm):
    ScamReport.objects.create(
        company_name="Global Staffing",
        normalized_company="global staffing",
        sender_domain="global-staffing.co.uk",
        status="confirmed",
        reviewed_at=timezone.now(),
    )
    rdap["global-staffing.co.uk"] = old()
    data = check_offer(candidate_client, "Write to hr@mail.global-staffing.co.uk to accept.")
    assert outcomes(data)["known_scam"] == "fail" and data["verdict"] == "scam"


def test_offer_text_is_checked_by_the_rules_when_the_model_fails(candidate_client, rdap, fake_llm):
    fake_llm.script(offers.PURPOSE, LlmPermanentError("bad request"))
    data = check_offer(candidate_client, SCAM_TEXT)
    assert data["status"] == "done" and data["verdict"] == "scam"


def test_without_a_model_text_still_works_and_uploads_are_refused(candidate_client, rdap, settings):
    settings.AI_LLM_BACKEND, settings.ANTHROPIC_API_KEY = "anthropic", ""
    assert check_offer(candidate_client, SCAM_TEXT)["verdict"] == "scam"
    upload = SimpleUploadedFile("offer.pdf", PDF, content_type="application/pdf")
    response = candidate_client.post(f"{BASE}/checks/offers/", {"file": upload}, format="multipart")
    assert response.status_code == 400 and response.data["code"] == "offer_rejected"


def test_an_uploaded_offer_is_read_by_the_model(candidate_client, rdap, fake_llm):
    fake_llm.script(
        offers.PURPOSE,
        {"company_name": "Acme Ltd", "fee_requested": True, "fee_excerpt": "pay £1,500 for your CoS"},
    )
    upload = SimpleUploadedFile("offer.pdf", PDF, content_type="application/pdf")
    response = candidate_client.post(f"{BASE}/checks/offers/", {"file": upload}, format="multipart")
    assert response.status_code == 202
    taskq.drain()
    check = OfferCheck.objects.get()
    assert check.file.name.startswith(f"candidates/{check.candidate_id}/offer-checks/")
    assert check.verdict == "scam"
    # The uploaded file is read to text in code; only its text reaches the model.
    content = fake_llm.calls(offers.PURPOSE)[0].messages[0]["content"]
    assert isinstance(content, str) and "<offer>" in content


def test_an_unreadable_upload_fails_with_a_way_forward(candidate_client, rdap, fake_llm):
    fake_llm.script(offers.PURPOSE, LlmPermanentError("cannot read"))
    upload = SimpleUploadedFile("offer.png", b"\x89PNG\r\n\x1a\n" + b"0" * 20, content_type="image/png")
    candidate_client.post(f"{BASE}/checks/offers/", {"file": upload}, format="multipart")
    taskq.drain()
    check = OfferCheck.objects.get()
    assert check.status == "failed" and "Paste the text" in check.error


def test_input_is_validated_and_checks_are_private(candidate_client, rdap, django_user_model):
    assert candidate_client.post(f"{BASE}/checks/offers/", {"text": ""}, format="json").status_code == 400
    upload = SimpleUploadedFile("offer.exe", b"MZ\x90\x00", content_type="application/octet-stream")
    assert (
        candidate_client.post(f"{BASE}/checks/offers/", {"file": upload}, format="multipart").status_code
        == 400
    )
    mine = check_offer(candidate_client, SCAM_TEXT)
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="other@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}/checks/offers/{mine['id']}/").status_code == 404
    assert other.delete(f"{BASE}/checks/offers/{mine['id']}/").status_code == 404
    assert len(candidate_client.get(f"{BASE}/checks/offers/").data) == 1
    assert candidate_client.delete(f"{BASE}/checks/offers/{mine['id']}/").status_code == 204
    assert not OfferCheck.objects.exists()


def test_a_retried_submission_is_one_check(candidate_client, rdap):
    headers = {"HTTP_IDEMPOTENCY_KEY": "offer-1"}
    first = candidate_client.post(f"{BASE}/checks/offers/", {"text": SCAM_TEXT}, format="json", **headers)
    again = candidate_client.post(f"{BASE}/checks/offers/", {"text": SCAM_TEXT}, format="json", **headers)
    assert first.data["id"] == again.data["id"] and OfferCheck.objects.count() == 1


def test_domain_ages_are_cached_by_registrable_domain(rdap):
    rdap["acme.co.uk"] = old()
    assert domains.registrable("mail.careers.acme.co.uk") == "acme.co.uk"
    assert domains.registrable("careers.acme.com") == "acme.com"
    assert domains.lookup("mail.acme.co.uk").status == "found"
    assert domains.lookup("acme.co.uk").status == "found"
    assert rdap["calls"] == ["acme.co.uk"]
    assert domains.lookup("never-registered.com").status == DomainRecord.Status.NOT_FOUND


# --- Reports ----------------------------------------------------------------------------------


@pytest.fixture
def listed_job():
    uk_register("Acme")
    services.process_postings([make_posting(make_feed()).pk])
    taskq.drain()
    job = Job.objects.get()
    assert job.visible
    return job


def reporter(django_user_model, n):
    client = APIClient()
    client.force_authenticate(
        django_user_model.objects.create_user(email=f"r{n}@example.com", password="pass-word-1234")
    )
    return client


@pytest.fixture
def moderator(make_staff):
    client = APIClient()
    client.force_authenticate(make_staff("mod@nasuru.com", can_moderate_listings=True))
    return client


def test_three_independent_reports_hide_a_job(listed_job, django_user_model):
    first = reporter(django_user_model, 1)
    assert (
        first.post(
            f"{BASE}/jobs/{listed_job.pk}/report/", {"details": "Asked me for money"}, format="json"
        ).status_code
        == 201
    )
    assert (
        first.post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json").status_code == 200
    )  # same person: one report
    reporter(django_user_model, 2).post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json")
    listed_job.refresh_from_db()
    assert listed_job.visible
    reporter(django_user_model, 3).post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json")
    listed_job.refresh_from_db()
    assert (listed_job.hidden_by_moderator, listed_job.visible) == (True, False)
    assert listed_job.moderation_note == scams.AUTO_HIDE_NOTE
    assert ScamReport.objects.count() == 3


def test_reporting_an_offer_never_lists_a_webmail_domain(candidate_client, rdap, fake_llm):
    fake_llm.script(offers.PURPOSE, {"company_name": "Fake Global Ltd"})
    data = check_offer(candidate_client, "From Fake Global Ltd. Pay the processing fee to agent@gmail.com")
    response = candidate_client.post(
        f"{BASE}/checks/offers/{data['id']}/report/", {"consent_to_publish": True}, format="json"
    )
    assert response.status_code == 201
    report = ScamReport.objects.get()
    assert report.sender_domain == "" and report.anonymous is True


def test_an_offer_with_nothing_to_list_cannot_be_reported(candidate_client, rdap):
    data = check_offer(candidate_client, "Pay the processing fee now.")
    response = candidate_client.post(f"{BASE}/checks/offers/{data['id']}/report/", {}, format="json")
    assert response.status_code == 400 and response.data["code"] == "report_rejected"


def test_confirming_blocks_the_employer_hides_the_job_and_closes_the_other_reports(
    listed_job, django_user_model, moderator
):
    for n in (1, 2):
        reporter(django_user_model, n).post(
            f"{BASE}/jobs/{listed_job.pk}/report/", {"consent_to_publish": n == 1}, format="json"
        )
    first = ScamReport.objects.get(reporter__email="r1@example.com")
    response = moderator.post(
        f"{BASE}/staff/scam-reports/{first.pk}/review/",
        {
            "confirm": True,
            "note": "Fee requests confirmed",
            "public_summary": "Asks candidates for a processing fee.",
            "publish": True,
        },
        format="json",
    )
    assert response.status_code == 200 and response.data["published"] is True
    assert Employer.objects.get(pk=listed_job.employer_id).is_blocked
    listed_job.refresh_from_db()
    assert listed_job.hidden_by_moderator and not listed_job.visible
    assert set(ScamReport.objects.values_list("status", flat=True)) == {"confirmed"}

    public = APIClient().get(f"{BASE}/scams/")
    assert public.status_code == 200
    assert public.data == [
        {
            "company_name": "Acme Ltd",
            "sender_domain": "",
            "summary": "Asks candidates for a processing fee.",
            "confirmed_at": public.data[0]["confirmed_at"],
        }
    ]


def test_publishing_needs_consent_and_a_summary(listed_job, django_user_model, moderator):
    reporter(django_user_model, 1).post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json")
    report = ScamReport.objects.get()
    url = f"{BASE}/staff/scam-reports/{report.pk}/review/"
    no_consent = moderator.post(url, {"confirm": True, "public_summary": "x", "publish": True}, format="json")
    assert no_consent.status_code == 400 and "didn't agree" in no_consent.data["detail"]
    ScamReport.objects.update(consent_to_publish=True)
    no_summary = moderator.post(url, {"confirm": True, "publish": True}, format="json")
    assert no_summary.status_code == 400
    dismissed_and_published = moderator.post(
        url, {"confirm": False, "public_summary": "x", "publish": True}, format="json"
    )
    assert dismissed_and_published.status_code == 400


def test_dismissing_every_report_brings_an_auto_hidden_job_back(listed_job, django_user_model, moderator):
    for n in (1, 2, 3):
        reporter(django_user_model, n).post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json")
    for report in ScamReport.objects.all():
        moderator.post(
            f"{BASE}/staff/scam-reports/{report.pk}/review/",
            {"confirm": False, "note": "Competitor spam"},
            format="json",
        )
    listed_job.refresh_from_db()
    assert (listed_job.hidden_by_moderator, listed_job.visible) == (False, True)


def test_staff_see_a_reporter_only_when_they_chose_to_be_named(
    listed_job, django_user_model, moderator, ai_client
):
    reporter(django_user_model, 1).post(
        f"{BASE}/jobs/{listed_job.pk}/report/", {"anonymous": False}, format="json"
    )
    reporter(django_user_model, 2).post(f"{BASE}/jobs/{listed_job.pk}/report/", {}, format="json")
    rows = moderator.get(f"{BASE}/staff/scam-reports/").data["results"]
    assert sorted(str(row["reporter"]) for row in rows) == ["None", "r1@example.com"]
    assert all(row["reports_on_job"] == 2 for row in rows)
    assert ai_client.get(f"{BASE}/staff/scam-reports/").status_code == 403


# --- The free, no-account offer checker (web.md §3, "limited anonymous use") -------------------


def public_check(text, client=None):
    """Paste an offer into the public tool, run the task, read the verdict back."""
    client = client or APIClient()
    response = client.post(f"{BASE}/tools/offer-check/", {"text": text}, format="json")
    assert response.status_code == 202, response.data
    taskq.drain()
    return client.get(f"{BASE}/tools/offer-check/{response.data['id']}/").data


def test_a_stranger_can_check_an_offer_without_an_account(rdap, fake_llm):
    # The same pipeline a candidate gets: the rules alone catch SCAM_TEXT's fee,
    # so the verdict holds even when the model can't read it.
    fake_llm.script(offers.PURPOSE, LlmPermanentError("bad request"))
    data = public_check(SCAM_TEXT)
    assert data["status"] == "done"
    assert data["verdict"] == "scam" and data["verdict_label"] == "Likely scam"
    assert outcomes(data)["fee_requested"] == "fail"


def test_the_public_checker_takes_text_only(rdap, fake_llm):
    # A pasted file is not part of the free tool: no text means nothing to check.
    file = SimpleUploadedFile("offer.pdf", PDF, content_type="application/pdf")
    response = APIClient().post(f"{BASE}/tools/offer-check/", {"file": file}, format="multipart")
    assert response.status_code == 400


def test_an_empty_paste_is_rejected(rdap):
    assert APIClient().post(f"{BASE}/tools/offer-check/", {"text": "   "}, format="json").status_code == 400


def test_an_anonymous_check_belongs_to_no_candidate(rdap, fake_llm):
    response = APIClient().post(f"{BASE}/tools/offer-check/", {"text": SCAM_TEXT}, format="json")
    assert OfferCheck.objects.get(pk=response.data["id"]).candidate_id is None


def test_a_stranger_cannot_read_a_signed_in_candidates_check(candidate_client, rdap, fake_llm):
    # A candidate's check must never surface through the public endpoint, even with its id.
    mine = candidate_client.post(f"{BASE}/checks/offers/", {"text": SCAM_TEXT}, format="json")
    assert APIClient().get(f"{BASE}/tools/offer-check/{mine.data['id']}/").status_code == 404
