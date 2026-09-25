"""The /api/ai/v1/ namespace and Idempotency-Key handling."""

import time
from datetime import UTC, datetime

import pytest
from django.db import transaction
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory, force_authenticate
from rest_framework.views import APIView

from apps.core.idempotency import idempotent
from apps.core.models import AuditLog, IdempotencyRecord


def test_meta_is_public_and_versioned(client, db):
    response = client.get("/api/ai/v1/meta/")
    assert response.status_code == 200
    body = response.json()
    assert body["api_version"] == "1"
    assert body["llm_enabled"] is True  # the fake backend is always available
    assert body["min_app_version"]


# --- Idempotency -------------------------------------------------------------


class _EffectView(APIView):
    """Creates one AuditLog row per real execution, so tests can count effects."""

    delay = 0.0

    @idempotent()
    def post(self, request):
        if request.data.get("fail"):
            raise serializers.ValidationError({"fail": "asked to fail"})
        row = AuditLog.objects.create(
            action=AuditLog.Action.CREATE, target_label=request.data.get("label", "")
        )
        if self.delay:
            time.sleep(self.delay)  # widens the race window for the concurrency test
        return Response({"id": row.pk, "label": row.target_label}, status=201)


class _StrictView(APIView):
    @idempotent(required=True)
    def post(self, request):
        return Response({"ok": True})


class _DatedView(APIView):
    """Returns a raw datetime, as PlanView does with ``chosen_at``."""

    @idempotent()
    def post(self, request):
        return Response({"chosen_at": datetime(2026, 9, 25, 10, 0, tzinfo=UTC)})


factory = APIRequestFactory()


def _call(view, user, body, key=None):
    headers = {"HTTP_IDEMPOTENCY_KEY": key} if key else {}
    request = factory.post("/api/ai/v1/test/", body, format="json", **headers)
    force_authenticate(request, user)
    # Mirror ATOMIC_REQUESTS: the whole request is one transaction.
    with transaction.atomic():
        return view.as_view()(request)


@pytest.mark.django_db
def test_a_retry_with_the_same_key_replays_the_first_response(ai_user):
    first = _call(_EffectView, ai_user, {"label": "a"}, key="k1")
    second = _call(_EffectView, ai_user, {"label": "a"}, key="k1")
    assert first.status_code == second.status_code == 201
    assert first.data == second.data
    assert second["Idempotent-Replayed"] == "true"
    assert AuditLog.objects.count() == 1


@pytest.mark.django_db
def test_reusing_a_key_for_a_different_body_is_refused(ai_user):
    _call(_EffectView, ai_user, {"label": "a"}, key="k1")
    response = _call(_EffectView, ai_user, {"label": "b"}, key="k1")
    assert response.status_code == 422
    assert response.data["code"] == "idempotency_key_reused"
    assert AuditLog.objects.count() == 1


@pytest.mark.django_db
def test_without_a_key_every_request_runs(ai_user):
    _call(_EffectView, ai_user, {"label": "a"})
    _call(_EffectView, ai_user, {"label": "a"})
    assert AuditLog.objects.count() == 2
    assert IdempotencyRecord.objects.count() == 0


@pytest.mark.django_db
def test_keys_are_scoped_per_user(ai_user, django_user_model):
    other = django_user_model.objects.create_user(email="other@example.com", password="pass-word-1234")
    _call(_EffectView, ai_user, {"label": "a"}, key="shared")
    _call(_EffectView, other, {"label": "a"}, key="shared")
    assert AuditLog.objects.count() == 2


@pytest.mark.django_db
def test_a_failed_request_is_not_recorded_so_the_retry_runs(ai_user):
    failed = _call(_EffectView, ai_user, {"label": "a", "fail": True}, key="k1")
    assert failed.status_code == 400
    assert IdempotencyRecord.objects.count() == 0
    retried = _call(_EffectView, ai_user, {"label": "a"}, key="k1")
    assert retried.status_code == 201
    assert AuditLog.objects.count() == 1


@pytest.mark.django_db
def test_a_required_key_is_enforced(ai_user):
    response = _call(_StrictView, ai_user, {})
    assert response.status_code == 400
    assert response.data["code"] == "idempotency_key_required"


@pytest.mark.django_db
def test_an_overlong_key_is_refused(ai_user):
    response = _call(_EffectView, ai_user, {"label": "a"}, key="x" * 200)
    assert response.status_code == 400


@pytest.mark.concurrency
@pytest.mark.django_db(transaction=True)
def test_concurrent_requests_with_one_key_have_one_effect(ai_user, run_concurrently):
    class SlowView(_EffectView):
        delay = 0.3

    results, errors = run_concurrently(lambda i: _call(SlowView, ai_user, {"label": "a"}, key="race"), 6)

    assert errors == [None] * 6
    assert AuditLog.objects.count() == 1
    assert IdempotencyRecord.objects.count() == 1
    bodies = {r.data["id"] for r in results}
    assert len(bodies) == 1, "every caller must see the same, committed response"
    assert sum(1 for r in results if r.get("Idempotent-Replayed") == "true") == 5


@pytest.mark.django_db
def test_a_response_with_a_datetime_is_stored_and_replayed(ai_user):
    # Storing response.data as-is raised "datetime is not JSON serializable".
    first = _call(_DatedView, ai_user, {}, key="dated")
    second = _call(_DatedView, ai_user, {}, key="dated")
    assert first.status_code == second.status_code == 200
    assert second.data == {"chosen_at": "2026-09-25T10:00:00Z"}
    assert second["Idempotent-Replayed"] == "true"
