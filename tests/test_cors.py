"""The web app's cross-origin requests (Next.js on its own origin)."""

import pytest
from django.test import override_settings

pytestmark = pytest.mark.django_db


@override_settings(CORS_ALLOWED_ORIGINS=["https://app.example"])
def test_preflight_allows_the_idempotency_key(client):
    # Without it the browser drops every idempotent write after the preflight.
    response = client.options(
        "/api/ai/v1/me/facts/",
        HTTP_ORIGIN="https://app.example",
        HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
        HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization, content-type, idempotency-key",
    )
    assert response.status_code == 200
    allowed = response["Access-Control-Allow-Headers"].lower()
    for header in ("authorization", "content-type", "idempotency-key"):
        assert header in allowed
