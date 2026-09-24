"""Shared fixtures for Nasuru AI tests.

Two rules hold for every test under tests/ai/:

* The LLM backend is the fake. No test can reach the network or spend money,
  even if a developer has ANTHROPIC_API_KEY in their environment.
* Race tests use real threads against real Postgres (``run_concurrently``).
  A mocked queue or a single connection cannot demonstrate any of the
  properties those tests exist to prove.
"""

import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from rest_framework.test import APIClient

from apps.core.llm import FakeLlm

User = get_user_model()


@pytest.fixture(autouse=True)
def fake_llm(settings):
    settings.AI_LLM_BACKEND = "fake"
    return FakeLlm.reset()


@pytest.fixture(autouse=True)
def broker(monkeypatch):
    """Record publishes instead of sending them to Celery.

    Returns the list of ``(task_id, queue, priority)`` that would have been sent.
    Thread-safe, because relay concurrency tests publish from several threads.
    """
    from apps.taskq import dispatch

    sent: list = []
    lock = threading.Lock()

    def record(task_id, queue, priority):
        with lock:
            sent.append((task_id, queue, priority))

    monkeypatch.setattr(dispatch, "send_to_broker", record)
    return sent


@pytest.fixture(autouse=True)
def vault_key(settings):
    """A fixed master key, so tests never depend on the derived development key."""
    import base64

    settings.VAULT_MASTER_KEY = base64.b64encode(b"k" * 32).decode()
    settings.VAULT_MASTER_KEY_ID = "test"
    settings.VAULT_ALLOW_DERIVED_KEY = False


@pytest.fixture(autouse=True)
def no_redis_rate_limits(settings):
    """Source fetches skip Redis unless a test turns limits on (``redis`` fixture)."""
    settings.SOURCES_RATE_LIMIT_ENABLED = False


@pytest.fixture
def redis(settings):
    """Real Redis with a per-test key prefix. Skips, with the reason shown, when
    Redis isn't running (`make infra`)."""
    import uuid

    from apps.taskq.ratelimit import get_redis

    client = get_redis()
    try:
        client.ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Redis is not reachable ({exc}); run `make infra`")
    prefix = f"test-{uuid.uuid4().hex}:"
    settings.TASKQ_REDIS_PREFIX = prefix
    yield client
    keys = list(client.scan_iter(f"{prefix}*"))
    if keys:
        client.delete(*keys)


@pytest.fixture
def make_staff(db):
    """``make_staff("a@nasuru.com", can_research=True)`` → a staff user with
    exactly those AdminProfile flags."""
    from apps.accounts.models import AdminProfile

    def make(email: str, role=User.Role.ADMIN, **flags):
        user = User.objects.create_user(email=email, password="pass-word-1234", role=role, is_staff=True)
        profile, _ = AdminProfile.objects.get_or_create(user=user)
        for field in AdminProfile.PERMISSION_FIELDS:
            setattr(profile, field, flags.get(field, False))
        profile.save()
        # Re-fetch: the post-save signal cached a default profile on ``user``.
        return User.objects.get(pk=user.pk)

    return make


@pytest.fixture
def researcher(make_staff):
    return make_staff("researcher@nasuru.com", can_research=True)


@pytest.fixture
def researcher_client(researcher):
    client = APIClient()
    client.force_authenticate(researcher)
    return client


@pytest.fixture
def web(monkeypatch):
    """A fake internet for apps.sources.fetch.

    ``web["https://x/page"] = (200, "<html>…</html>")`` or ``(304, "")``, or an
    Exception instance to raise. robots.txt is 404 (allow all) unless set.
    Every request is recorded in ``web.requests`` as ``(url, headers)``.
    """
    from apps.sources import fetch

    class Web(dict):
        requests: list

    pages = Web()
    pages.requests = []

    def http_get(url, headers, timeout):
        pages.requests.append((url, dict(headers)))
        entry = pages.get(url, (404, "not found"))
        if isinstance(entry, Exception):
            raise entry
        status_code, body = entry[0], entry[1]
        extra = entry[2] if len(entry) > 2 else {}
        content_type = "text/html" if body.lstrip().startswith("<") else "text/plain"
        return fetch.HttpResponse(
            status=status_code, headers={"content-type": content_type, **extra}, text=body
        )

    monkeypatch.setattr(fetch, "http_get", http_get)
    return pages


@pytest.fixture
def ai_user(db):
    return User.objects.create_user(
        email="chidinma@example.com", password="pass-word-1234", first_name="Chidinma"
    )


@pytest.fixture
def ai_client(ai_user):
    client = APIClient()
    client.force_authenticate(ai_user)
    return client


@pytest.fixture
def run_concurrently():
    """Run ``fn(i)`` in ``n`` threads released together by a barrier.

    Returns ``(results, errors)``, each a list indexed by thread. Every thread
    closes its own database connection, or the test database cannot be dropped.
    """

    def run(fn, n: int, timeout: float = 30.0):
        barrier = threading.Barrier(n)
        results: list = [None] * n
        errors: list = [None] * n

        def worker(i: int):
            try:
                barrier.wait(timeout)
                results[i] = fn(i)
            except BaseException as exc:  # noqa: BLE001 - reported to the test
                errors[i] = exc
            finally:
                connection.close()

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout)
            assert not thread.is_alive(), "a concurrent worker did not finish (deadlock?)"
        return results, errors

    return run
