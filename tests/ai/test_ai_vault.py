"""apps.candidates vault (M5-1, M5-3): envelope encryption, access log, expiry,
resumable uploads and the funds checker."""

import base64
import hashlib
import io
from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from jobs_support import settle
from rest_framework.test import APIClient

from apps.candidates import funds, services, uploads, vault
from apps.candidates.models import CandidateDocument, CandidateKey, DocumentAccess, UploadSession
from apps.notify.models import Delivery
from apps.pathways.models import RouteCost
from apps.rules.models import Route
from apps.sources.models import Fact, FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me"


def _text_pdf(text: str) -> bytes:
    """A real PDF with a text layer, so the in-code text extractor can read it."""
    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buf.getvalue()


# A statement-like PDF with a real text layer; the funds checker reads its text
# in code before the (faked) model call.
PDF = _text_pdf("Bank statement. Opening balance 500000. Closing balance 1200000. " * 8)


@pytest.fixture
def candidate(ai_user):
    ai_user.last_name = "Okafor"
    ai_user.save()
    return services.get_or_create_candidate(ai_user)


def upload(client, content=PDF, kind="passport_bio", name="passport.pdf"):
    return client.post(
        f"{BASE}/documents/", {"file": SimpleUploadedFile(name, content), "kind": kind}, format="multipart"
    )


# --- Envelope encryption ----------------------------------------------------------------------


def test_files_are_encrypted_at_rest_and_bound_to_their_owner(candidate, django_user_model):
    blob = vault.encrypt(candidate, b"passport scan")
    assert blob.startswith(vault.MAGIC) and b"passport scan" not in blob
    assert vault.decrypt(candidate, blob) == b"passport scan"
    other = services.get_or_create_candidate(
        django_user_model.objects.create_user(email="x@example.com", password="pass-word-1234")
    )
    with pytest.raises(Exception):  # noqa: B017 - InvalidTag: a file moved to another candidate won't open
        vault.decrypt(other, blob)
    key = CandidateKey.objects.get(candidate=candidate)
    assert key.master_key_id == "test" and len(bytes(key.wrapped_key)) == 12 + 32 + 16


def test_files_from_before_the_vault_still_read(candidate):
    assert vault.decrypt(candidate, b"%PDF-legacy") == b"%PDF-legacy"


def test_shredding_the_key_makes_every_file_unreadable(candidate):
    blob = vault.encrypt(candidate, b"secret")
    assert vault.shred(candidate) is True
    with pytest.raises(vault.Shredded):
        vault.decrypt(candidate, blob)
    assert vault.shred(candidate) is False  # once


def test_production_refuses_to_run_without_a_master_key(candidate, settings):
    settings.VAULT_MASTER_KEY, settings.VAULT_ALLOW_DERIVED_KEY = "", False
    with pytest.raises(ImproperlyConfigured):
        vault.encrypt(candidate, b"x")


def test_rotating_the_master_key_rewraps_without_touching_files(candidate, settings):
    from django.core.management import call_command

    old = settings.VAULT_MASTER_KEY
    blob = vault.encrypt(candidate, b"before rotation")
    settings.VAULT_MASTER_KEY, settings.VAULT_MASTER_KEY_ID = base64.b64encode(b"n" * 32).decode(), "v2"
    with pytest.raises(ImproperlyConfigured, match="'test'"):
        vault.decrypt(candidate, blob)  # without the old key: said plainly, never garbage
    settings.VAULT_PREVIOUS_MASTER_KEYS = f"test:{old}"
    assert vault.decrypt(candidate, blob) == b"before rotation"
    call_command("vault_rewrap")
    assert CandidateKey.objects.get(candidate=candidate).master_key_id == "v2"
    settings.VAULT_PREVIOUS_MASTER_KEYS = ""
    assert vault.decrypt(candidate, blob) == b"before rotation"  # the same file, now under the new master key


# --- Documents: upload, download, the log -----------------------------------------------------


def test_upload_encrypts_download_decrypts_and_every_access_is_logged(ai_client, candidate):
    created = upload(ai_client)
    assert created.status_code == 202
    document = CandidateDocument.objects.get()
    assert vault.is_encrypted(document.file)
    download = ai_client.get(f"{BASE}/documents/{document.pk}/download/")
    assert download.status_code == 200 and b"".join(download) == PDF
    assert (
        download["Cache-Control"] == "private, no-store" and "attachment" in download["Content-Disposition"]
    )
    log = ai_client.get(f"{BASE}/documents/access-log/").data
    assert [(row["action"], row["actor_label"]) for row in log] == [("download", "you"), ("upload", "you")]


def test_the_model_reading_a_cv_is_logged_as_such(ai_client, candidate):
    upload(ai_client, kind="cv", name="cv.pdf")
    settle()
    actions = set(DocumentAccess.objects.values_list("action", "actor_label"))
    assert ("extract", "Nasuru (automatic)") in actions


def test_documents_are_private(ai_client, candidate, django_user_model):
    upload(ai_client)
    document = CandidateDocument.objects.get()
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}/documents/{document.pk}/download/").status_code == 404
    assert not DocumentAccess.objects.filter(action="download").exists()


def test_deleting_is_logged_and_removes_the_file(ai_client, candidate):
    upload(ai_client)
    document = CandidateDocument.objects.get()
    path = document.file.path
    assert ai_client.delete(f"{BASE}/documents/{document.pk}/").status_code == 204
    import os

    assert not os.path.exists(path)
    assert DocumentAccess.objects.filter(document_id=document.pk, action="delete").exists()


# --- Expiry -----------------------------------------------------------------------------------


def test_passports_warn_a_year_ahead_other_documents_ninety_days(ai_client, candidate):
    upload(ai_client)
    upload(ai_client, content=PDF + b"2", kind="tb_certificate", name="tb.pdf")
    passport, tb = (
        CandidateDocument.objects.get(kind="passport_bio"),
        CandidateDocument.objects.get(kind="tb_certificate"),
    )
    today = timezone.localdate()
    response = ai_client.patch(
        f"{BASE}/documents/{passport.pk}/",
        {"expires_on": (today + timedelta(days=200)).isoformat(), "label": "Passport"},
        format="json",
    )
    assert response.status_code == 200 and response.data["label"] == "Passport"
    ai_client.patch(
        f"{BASE}/documents/{tb.pk}/", {"expires_on": (today + timedelta(days=200)).isoformat()}, format="json"
    )
    warnings = ai_client.get(f"{BASE}/documents/expiring/").data["warnings"]
    assert [w["kind"] for w in warnings] == ["passport_bio"]
    assert "renew it before you apply" in warnings[0]["message"]
    bad = ai_client.patch(
        f"{BASE}/documents/{tb.pk}/",
        {"issued_on": today.isoformat(), "expires_on": (today - timedelta(days=1)).isoformat()},
        format="json",
    )
    assert bad.status_code == 400


def test_expiry_reminders_are_scheduled_once_per_threshold(ai_client, candidate):
    upload(ai_client)
    today = timezone.localdate()
    CandidateDocument.objects.update(expires_on=today + timedelta(days=80))
    assert services.schedule_expiry_reminders(today) == 1
    services.schedule_expiry_reminders(today)
    keys = set(Delivery.objects.values_list("dedupe_key", flat=True))
    assert keys == {f"expiry:{CandidateDocument.objects.get().pk}:{today + timedelta(days=80)}:d90"}


# --- Resumable uploads ------------------------------------------------------------------------


def open_upload(client, content):
    return client.post(
        f"{BASE}/uploads/",
        {
            "kind": "bank_statement",
            "filename": "statement.pdf",
            "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        },
        format="json",
    ).data


def put(client, session, index, data):
    return client.put(
        f"{BASE}/uploads/{session['id']}/chunks/{index}/", data=data, content_type="application/octet-stream"
    )


def test_a_dropped_upload_resumes_from_the_chunks_that_arrived(ai_client, candidate):
    content = b"%PDF-1.4\n" + bytes(range(256)) * 9000  # about 2.3 MB: three chunks
    session = open_upload(ai_client, content)
    size = session["chunk_size"]
    assert session["total_chunks"] == 3
    assert put(ai_client, session, 2, content[2 * size :]).data["received"] == [2]  # any order
    put(ai_client, session, 0, content[:size])
    assert ai_client.get(f"{BASE}/uploads/{session['id']}/").data["received"] == [
        0,
        2,
    ]  # after the drop: what's missing?
    early = ai_client.post(f"{BASE}/uploads/{session['id']}/complete/")
    assert early.status_code == 400 and "[1]" in early.data["detail"]
    put(ai_client, session, 1, content[size : 2 * size])
    put(ai_client, session, 1, content[size : 2 * size])  # a resend is harmless
    done = ai_client.post(f"{BASE}/uploads/{session['id']}/complete/")
    assert done.status_code == 201 and done.data["kind"] == "bank_statement"
    again = ai_client.post(f"{BASE}/uploads/{session['id']}/complete/")
    assert again.status_code == 200 and again.data["id"] == done.data["id"]
    document = CandidateDocument.objects.get()
    assert vault.read(document.file, candidate) == content
    assert not UploadSession.objects.get().parts.exists()


def test_chunks_are_checked(ai_client, candidate):
    content = b"%PDF-1.4\n" + b"x" * 100
    session = open_upload(ai_client, content)
    assert put(ai_client, session, 0, content[:50]).status_code == 400  # wrong length
    assert put(ai_client, session, 5, content).status_code == 400  # out of range
    tampered = b"%PDF-1.4\n" + b"y" * 100
    put(ai_client, session, 0, tampered)
    failed = ai_client.post(f"{BASE}/uploads/{session['id']}/complete/")
    assert failed.status_code == 400 and "checksum" in failed.data["detail"]
    assert not CandidateDocument.objects.exists()


def test_abandoned_uploads_expire_with_their_chunks(ai_client, candidate):
    content = b"%PDF-1.4\n" + b"x" * 100
    session = open_upload(ai_client, content)
    put(ai_client, session, 0, content)
    UploadSession.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert uploads.expire_stale() == 1
    assert not UploadSession.objects.get().parts.exists()
    assert put(ai_client, session, 0, content).status_code == 400


# --- The funds checker ------------------------------------------------------------------------


def statement(start, days, balance, holder="Chidinma Okafor", currency="NGN", deposits=()):
    lines = [
        {"date": (start + timedelta(days=i)).isoformat(), "amount": -1000.0, "balance": balance - 1000 * i}
        for i in range(0, days, 3)
    ]
    for day_offset, amount in deposits:
        lines.append(
            {
                "date": (start + timedelta(days=day_offset)).isoformat(),
                "amount": amount,
                "balance": None,
                "description": "Transfer in",
            }
        )
    return {
        "account_holder": holder,
        "currency": currency,
        "period_start": start.isoformat(),
        "period_end": (start + timedelta(days=days - 1)).isoformat(),
        "opening_balance": balance,
        "lines": lines,
    }


def by_check(result):
    return {c["check"]: c for c in result["checks"]}


def test_twenty_eight_days_above_the_threshold_meets_the_rule():
    today = date(2026, 9, 24)
    result = funds.analyse(
        [statement(date(2026, 8, 10), 40, 30_000_000.0)],
        holder_names=["Chidinma Okafor"],
        required=Decimal("25000000"),
        required_currency="NGN",
        days_needed=28,
        max_age_days=31,
        today=today,
    )
    checks = by_check(result)
    assert result["verdict"] == "meets"
    assert (checks["coverage"]["outcome"], checks["coverage"]["days"]) == ("pass", 40)
    assert checks["lowest_balance"]["outcome"] == "pass" and checks["account_holder"]["outcome"] == "pass"


def test_short_coverage_a_dip_and_an_old_statement_each_fall_short():
    today = date(2026, 9, 24)
    short = funds.analyse(
        [statement(date(2026, 9, 1), 20, 30_000_000.0)],
        holder_names=["Chidinma Okafor"],
        required=Decimal("25000000"),
        required_currency="NGN",
        days_needed=28,
        max_age_days=31,
        today=today,
    )
    assert by_check(short)["coverage"]["outcome"] == "fail" and short["verdict"] == "falls_short"
    dipped = funds.analyse(
        [statement(date(2026, 8, 10), 40, 25_010_000.0)],
        holder_names=["Chidinma Okafor"],
        required=Decimal("25000000"),
        required_currency="NGN",
        days_needed=28,
        max_age_days=31,
        today=today,
    )
    assert by_check(dipped)["lowest_balance"]["outcome"] == "fail"
    old = funds.analyse(
        [statement(date(2026, 6, 1), 40, 30_000_000.0)],
        holder_names=["Chidinma Okafor"],
        required=Decimal("25000000"),
        required_currency="NGN",
        days_needed=28,
        max_age_days=31,
        today=today,
    )
    assert by_check(old)["age"]["outcome"] == "fail"


def test_large_deposits_and_someone_elses_account_are_flagged():
    result = funds.analyse(
        [
            statement(
                date(2026, 8, 10), 40, 5_000_000.0, holder="Emeka Okafor Snr", deposits=[(30, 20_000_000.0)]
            )
        ],
        holder_names=["Chidinma Okafor"],
        required=None,
        required_currency="",
        days_needed=None,
        max_age_days=None,
        today=date(2026, 9, 24),
    )
    checks = by_check(result)
    assert (
        checks["large_deposits"]["outcome"] == "warn"
        and checks["large_deposits"]["deposits"][0]["amount"] == "20000000.0"
    )
    assert checks["account_holder"]["outcome"] == "pass"  # shares "Okafor": not flagged on a surname alone
    stranger = funds.analyse(
        [statement(date(2026, 8, 10), 40, 5_000_000.0, holder="Adaeze Nwosu")],
        holder_names=["Chidinma Okafor"],
        required=None,
        required_currency="",
        days_needed=None,
        max_age_days=None,
        today=date(2026, 9, 24),
    )
    assert by_check(stranger)["account_holder"]["outcome"] == "warn"
    assert result["verdict"] == "cant_tell"  # no rule on record: said, not guessed


def test_the_funds_check_end_to_end_with_the_routes_sourced_rule(ai_client, candidate, fake_llm):
    source = Source.objects.create(name="UKVI", url="https://www.gov.uk/guidance/financial-evidence")
    route = Route.objects.create(code="gb-student", country="GB", name="Student visa", family="study")
    RouteCost.objects.create(
        route=route,
        category="proof_of_funds",
        label="Maintenance",
        amount=Decimal("12000"),
        currency="GBP",
        source=source,
    )
    Fact.objects.create(key="funds.gb-student.days", label="Days held", value=28, source=source)
    Fact.objects.create(key="funds.gb-student.max_age_days", label="Statement age", value=31, source=source)
    FxRate.objects.create(source=source, base="GBP", rate=Decimal("2000"), as_of=date(2026, 9, 1))
    today = timezone.localdate()
    fake_llm.script(funds.PURPOSE, statement(today - timedelta(days=35), 34, 30_000_000.0))
    upload(ai_client, kind="bank_statement", name="statement.pdf")
    document = CandidateDocument.objects.get()
    response = ai_client.post(
        f"{BASE}/funds-checks/", {"documents": [str(document.pk)], "route": "gb-student"}, format="json"
    )
    assert response.status_code == 202
    settle()
    check = ai_client.get(f"{BASE}/funds-checks/{response.data['id']}/").data
    results = check["results"]
    assert check["status"] == "done" and results["verdict"] == "meets" and results["information_only"] is True
    assert results["rule"]["guidance_url"] == "https://www.gov.uk/guidance/financial-evidence"
    assert "converted at 2000" in by_check(results)["lowest_balance"]["detail"]  # £12,000 → ₦24,000,000
    assert ("check", "Nasuru (automatic)") in set(DocumentAccess.objects.values_list("action", "actor_label"))


def test_only_bank_statements_can_be_checked(ai_client, candidate):
    upload(ai_client)
    document = CandidateDocument.objects.get()
    response = ai_client.post(f"{BASE}/funds-checks/", {"documents": [str(document.pk)]}, format="json")
    assert response.status_code == 400 and response.data["code"] == "funds_error"


def test_legacy_plaintext_documents_are_encrypted_in_place(candidate):
    from django.core.files.base import ContentFile
    from django.core.management import call_command

    document = CandidateDocument(
        candidate=candidate,
        kind="passport_bio",
        original_filename="old.pdf",
        content_type="application/pdf",
        size_bytes=len(PDF),
        sha256="0" * 64,
    )
    document.file.save("old.pdf", ContentFile(PDF), save=False)  # stored the old, unencrypted way
    document.save()
    call_command("vault_encrypt_legacy")
    document.refresh_from_db()
    assert vault.is_encrypted(document.file) and vault.read(document.file, candidate) == PDF
    call_command("vault_encrypt_legacy")  # idempotent
    assert vault.read(CandidateDocument.objects.get().file, candidate) == PDF
