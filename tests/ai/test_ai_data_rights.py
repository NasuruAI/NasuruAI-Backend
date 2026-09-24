"""Data rights (D5, B21): export everything; erase with the key shredded first."""

import io
import json
import os
import zipfile
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.utils import timezone
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.candidates import data_rights, services, vault
from apps.candidates.models import Candidate, CandidateDocument, DataExport, ErasureRecord
from apps.core.models import AuditLog
from apps.jobs import services as job_services
from apps.jobs.models import Job, ScamReport
from apps.notify import services as notify
from apps.notify.models import Delivery, Device
from apps.tracking import services as tracking

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me/data"
PASSPORT = b"%PDF-1.4 passport scan"
PASSWORD = "pass-word-1234"


@pytest.fixture
def candidate(ai_user, ai_client):
    candidate = services.get_or_create_candidate(ai_user)
    services.add_fact(candidate, "skill", {"name": "SQL"})
    ai_client.post(
        "/api/ai/v1/me/documents/",
        {"file": SimpleUploadedFile("p.pdf", PASSPORT), "kind": "passport_bio"},
        format="multipart",
    )
    job_services.process_postings([make_posting(make_feed()).pk])
    settle()
    job = Job.objects.get()
    tracking.create_card(candidate, job=job)
    notify.register_device(ai_user, token="device-token-secret", platform="android")
    ScamReport.objects.create(
        reporter=ai_user, job=job, company_name="Acme Ltd", details="They asked me for ₦200,000."
    )
    return candidate


def export_zip(client) -> zipfile.ZipFile:
    started = client.post(f"{BASE}/exports/")
    assert started.status_code == 202
    settle()
    response = client.get(f"{BASE}/exports/{started.data['id']}/download/")
    assert response.status_code == 200 and response["Content-Type"] == "application/zip"
    return zipfile.ZipFile(io.BytesIO(b"".join(response)))


# --- Export -----------------------------------------------------------------------------------


def test_the_export_holds_every_record_and_file_but_no_secret(
    ai_client, candidate, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        archive = export_zip(ai_client)
    data = json.loads(archive.read("data.json"))["records"]
    for label in (
        "candidates.Candidate",
        "candidates.ProfileFact",
        "candidates.CandidateDocument",
        "tracking.Application",
        "tracking.Event",
        "notify.Device",
        "candidates.DocumentAccess",
    ):
        assert label in data, label
    document = data["candidates.CandidateDocument"][0]
    assert archive.read(document["file"]) == PASSPORT  # decrypted
    raw = archive.read("data.json").decode()
    assert "device-token-secret" not in raw and "wrapped_key" not in raw
    assert "jobs.ScamReport" not in data  # reports aren't only the reporter's
    assert "candidates.DataExport" not in data
    assert AuditLog.objects.filter(action="data_export").exists()


def test_the_stored_export_is_encrypted_private_and_expires(ai_client, candidate, django_user_model):
    started = ai_client.post(f"{BASE}/exports/")
    settle()
    export = DataExport.objects.get()
    assert vault.is_encrypted(export.file) and export.expires_at > timezone.now() + timedelta(days=6)
    assert ai_client.post(f"{BASE}/exports/").data["id"] == started.data["id"]  # one a day
    other = APIClient()
    other.force_authenticate(django_user_model.objects.create_user(email="o@example.com", password=PASSWORD))
    assert other.get(f"{BASE}/exports/{export.pk}/download/").status_code == 404
    DataExport.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert data_rights.expire_exports() == 1
    assert ai_client.get(f"{BASE}/exports/{export.pk}/download/").status_code == 404


# --- Erasure ----------------------------------------------------------------------------------


def test_erasure_needs_the_password_and_the_words(ai_client, candidate):
    assert (
        ai_client.post(
            f"{BASE}/erase/", {"password": "wrong", "confirm": "DELETE MY DATA"}, format="json"
        ).status_code
        == 400
    )
    assert (
        ai_client.post(f"{BASE}/erase/", {"password": PASSWORD, "confirm": "yes"}, format="json").status_code
        == 400
    )
    assert Candidate.objects.filter(pk=candidate.pk).exists()


def test_the_key_is_shredded_at_once_then_everything_goes(ai_client, ai_user, candidate):
    document = CandidateDocument.objects.get()
    path = document.file.path
    with open(path, "rb") as handle:
        stored = handle.read()  # a stray copy, as a backup would hold

    response = ai_client.post(
        f"{BASE}/erase/", {"password": PASSWORD, "confirm": "DELETE MY DATA"}, format="json"
    )
    assert response.status_code == 202
    with pytest.raises(vault.Shredded):
        vault.decrypt(candidate, stored)  # unreadable before the clean-up even runs

    settle()
    assert not Candidate.objects.filter(pk=candidate.pk).exists()
    assert not CandidateDocument.objects.exists() and not os.path.exists(path)
    assert not Device.objects.exists() and not Delivery.objects.filter(recipient=ai_user).exists()
    record = ErasureRecord.objects.get()
    assert (
        record.completed_at is not None and record.files_deleted >= 1 and record.candidate_ref == candidate.pk
    )

    report = ScamReport.objects.get()  # it protects others: kept, but nothing links it to them
    assert (report.reporter_id, report.details) == (None, "")
    assert (
        get_user_model().objects.filter(pk=ai_user.pk).exists()
    )  # the agency account is the agency's to close


def test_erasing_twice_is_harmless(ai_client, candidate):
    ai_client.post(f"{BASE}/erase/", {"password": PASSWORD, "confirm": "DELETE MY DATA"}, format="json")
    settle()
    again = ai_client.post(
        f"{BASE}/erase/", {"password": PASSWORD, "confirm": "DELETE MY DATA"}, format="json"
    )
    assert again.status_code == 400 and "no Nasuru AI data" in again.data["detail"]
