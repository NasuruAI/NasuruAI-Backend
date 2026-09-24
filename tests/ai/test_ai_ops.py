"""apps.ops — the staff console's back end: overview, ATS health with a
once-a-day alert, the task queue with replay, and audited candidate support."""

import copy
from datetime import timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.answerpacks.models import FormField, FormSchema
from apps.billing.models import Plan, Subscription
from apps.candidates import services as candidate_services
from apps.candidates.models import DocumentAccess
from apps.core.models import AuditLog
from apps.ingestion import http as ingest_http
from apps.jobs import services as job_services
from apps.jobs.models import Job
from apps.notify.models import Delivery
from apps.ops import services
from apps.ops.models import AtsRegressionRun
from apps.taskq import api as taskq
from apps.taskq.models import TaskRun

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/staff"
GH = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/{}"


def staff_client(make_staff, email, **flags):
    client = APIClient()
    user = make_staff(email, **flags)
    client.force_authenticate(user)
    return client, user


@pytest.fixture
def engineer(make_staff):
    return staff_client(make_staff, "eng@nasuru.com", can_operate_ai=True)


@pytest.fixture
def support(make_staff):
    return staff_client(make_staff, "support@nasuru.com", can_support_candidates=True)


# --- Permissions ------------------------------------------------------------------------------


def test_each_area_needs_its_own_flag(engineer, support, researcher_client, ai_client):
    eng, _ = engineer
    sup, _ = support
    assert eng.get(f"{BASE}/task-queue/").status_code == 200
    assert sup.get(f"{BASE}/task-queue/").status_code == 403
    assert sup.get(f"{BASE}/candidates/", {"q": "chidinma@example.com"}).status_code == 200
    assert eng.get(f"{BASE}/candidates/", {"q": "chidinma@example.com"}).status_code == 403
    assert researcher_client.get(f"{BASE}/overview/").status_code == 200  # anyone on the AI team
    assert ai_client.get(f"{BASE}/overview/").status_code == 403


# --- ATS health -------------------------------------------------------------------------------


@pytest.fixture
def greenhouse_forms(monkeypatch, settings):
    settings.INGESTION_RATE_LIMIT_ENABLED = False
    served = {}

    def get(url, params, headers, timeout):
        entry = served.get(url, (404, None))
        status, body = entry if isinstance(entry, tuple) else (200, entry)
        return status, {}, copy.deepcopy(body)

    monkeypatch.setattr(ingest_http, "http_get_json", get)
    feed = make_feed()
    for n in range(4):
        posting = make_posting(feed, str(n), title=f"Role {n}")
        job_services.process_postings([posting.pk])
    settle()
    for n, job in enumerate(Job.objects.order_by("title")):
        schema = FormSchema.objects.create(
            job=job, posting_hash=f"v{n}", ats="greenhouse", extractor="greenhouse-api/1", status="ready"
        )
        FormField.objects.create(
            schema=schema,
            key="first_name",
            label="First Name",
            field_type="text",
            category="personal",
            order=0,
        )
        served[GH.format(job.sources.get().posting.external_id)] = {
            "questions": [
                {
                    "label": "First Name",
                    "required": True,
                    "fields": [{"name": "first_name", "type": "input_text"}],
                }
            ]
        }
    return served


def test_a_healthy_ats_passes_quietly(greenhouse_forms, engineer):
    runs = services.run_regression()
    greenhouse = next(r for r in runs if r["ats"] == "greenhouse")
    assert (greenhouse["rate"], greenhouse["checked"]) == ("1.0000", 4)
    assert not Delivery.objects.exists()
    eng, _ = engineer
    rows = eng.get(f"{BASE}/ats-health/").data["ats"]
    assert rows[0]["latest"]["below_target"] is False


def test_a_broken_ats_alerts_once_per_day(greenhouse_forms, engineer):
    for key in list(greenhouse_forms)[:2]:
        greenhouse_forms[key] = {
            "questions": [{"label": "Name", "fields": [{"name": "full_name", "type": "input_text"}]}]
        }
    services.run_regression()
    services.run_regression()  # the nightly job firing twice
    run = AtsRegressionRun.objects.get(ats="greenhouse")
    assert (float(run.rate), run.alerted) == (0.5, True)
    assert run.failing[0]["missing_keys"] == ["first_name"]
    alerts = Delivery.objects.filter(dedupe_key__startswith="ats-alert:greenhouse:")
    assert set(alerts.values_list("recipient__email", flat=True)) == {"eng@nasuru.com"}
    assert alerts.filter(channel="in_app").count() == 1


# --- The task queue ---------------------------------------------------------------------------


def test_the_queue_view_groups_dead_tasks_and_masks_payloads(engineer):
    import ai_task_kinds  # noqa: F401 - registers test.always_fails

    enqueued = taskq.enqueue("test.always_fails", {"label": "x", "email": "a@b.c"})
    TaskRun.objects.filter(pk=enqueued.id).update(
        state="dead", error="RuntimeError: boom", finished_at=timezone.now()
    )
    eng, _ = engineer
    data = eng.get(f"{BASE}/task-queue/").data
    group = data["dead_last_7_days"][0]
    assert group["kind"] == "test.always_fails" and group["count"] == 1
    assert group["sample_payload"] == {"label": "x", "email": "***"}


def test_replay_requeues_dead_tasks_and_is_audited(engineer, django_capture_on_commit_callbacks):
    import ai_task_kinds  # noqa: F401

    enqueued = taskq.enqueue("test.effect", {"label": "replayed"})
    TaskRun.objects.filter(pk=enqueued.id).update(state="dead", finished_at=timezone.now())
    eng, user = engineer
    with django_capture_on_commit_callbacks(execute=True):
        response = eng.post(f"{BASE}/task-queue/replay/", {"ids": [str(enqueued.id)]}, format="json")
    assert response.data["replayed"] == [str(enqueued.id)]
    assert TaskRun.objects.get(pk=enqueued.id).state in ("pending", "dispatched")  # back in the queue
    assert AuditLog.objects.filter(actor=user, target_label="task replay").exists()
    again = eng.post(f"{BASE}/task-queue/replay/", {"ids": [str(enqueued.id)]}, format="json")
    assert again.data["skipped"] == [str(enqueued.id)]  # not dead any more: nothing to replay


# --- Candidate support ------------------------------------------------------------------------


@pytest.fixture
def candidate(ai_user, ai_client):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    ai_client.post(
        "/api/ai/v1/me/documents/",
        {"file": SimpleUploadedFile("p.pdf", b"%PDF-1.4 passport"), "kind": "passport_bio"},
        format="multipart",
    )
    return candidate


def test_support_sees_the_account_but_not_documents(support, candidate):
    sup, _ = support
    found = sup.get(f"{BASE}/candidates/", {"q": "chidinma@example.com"}).data["results"]
    assert [row["email"] for row in found] == ["chidinma@example.com"]
    summary = sup.get(f"{BASE}/candidates/{candidate.pk}/").data
    assert (
        summary["documents"][0]["kind"] == "passport_bio"
        and "original_filename" not in summary["documents"][0]
    )
    assert not DocumentAccess.objects.filter(action__in=["view", "download"]).exists()


def test_opening_a_document_needs_a_reason_and_is_logged_three_ways(
    support, candidate, ai_client, django_capture_on_commit_callbacks
):
    sup, user = support
    document = candidate.documents.get()
    url = f"{BASE}/candidates/{candidate.pk}/documents/{document.pk}/open/"
    assert sup.post(url, {"reason": "because"}, format="json").status_code == 400
    with django_capture_on_commit_callbacks(execute=True):
        opened = sup.post(
            url, {"reason": "The candidate asked us to check the passport expiry date."}, format="json"
        )
    assert opened.status_code == 200 and b"".join(opened) == b"%PDF-1.4 passport"
    access = DocumentAccess.objects.get(action="download")
    assert access.actor == user and access.actor_label.startswith("staff:")
    assert AuditLog.objects.filter(
        action="document_download", actor=user, metadata__reason__icontains="expiry"
    ).exists()
    told = Delivery.objects.get(recipient=candidate.user, channel="in_app")
    assert "check the passport expiry date" in told.body
    log = ai_client.get("/api/ai/v1/me/documents/access-log/").data
    assert log[0]["actor_label"].startswith("staff:")


def test_extending_a_pass_needs_a_reason_and_is_audited(
    support, candidate, django_capture_on_commit_callbacks
):
    call_command("seed_plans")
    plan = Plan.objects.get(code="plus")
    now = timezone.now()
    subscription = Subscription.objects.create(
        candidate=candidate, plan=plan, starts_at=now, ends_at=now + timedelta(days=5)
    )
    sup, user = support
    url = f"{BASE}/candidates/{candidate.pk}/extend/"
    assert sup.post(url, {"days": 7, "reason": "short"}, format="json").status_code == 400
    with django_capture_on_commit_callbacks(execute=True):
        extended = sup.post(
            url, {"days": 7, "reason": "Outage on 20 Sep stopped them using the pass."}, format="json"
        )
    assert extended.status_code == 200
    subscription.refresh_from_db()
    assert subscription.ends_at == now + timedelta(days=12)
    assert AuditLog.objects.filter(actor=user, target_label="subscription extended").exists()


def test_support_can_trigger_a_recompute(support, candidate):
    sup, _ = support
    assert sup.post(f"{BASE}/candidates/{candidate.pk}/recompute/").status_code == 202
    assert TaskRun.objects.filter(kind="rules.recompute_candidate").exists()


def test_the_overview_counts(researcher_client, candidate):
    data = researcher_client.get(f"{BASE}/overview/").data
    assert {
        "freshness",
        "reviews_overdue",
        "stale_rules",
        "jobs_verified_today",
        "scam_reports_open",
        "dead_tasks_24h",
        "ats",
    } <= set(data)
