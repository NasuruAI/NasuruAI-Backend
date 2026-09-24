"""apps.taskq under real concurrency: threads, separate connections, real commits.

Each test here would pass trivially with one thread. They exist because the
guarantees in docs/nasuru-ai/job-queue.md only mean something when several
workers, relays and requests hit the same rows at once.
"""

import threading
from collections import Counter
from datetime import timedelta

import ai_task_kinds as kinds
import pytest
from django.db import connection, transaction
from django.utils import timezone

from apps.taskq import api, dispatch
from apps.taskq.models import TaskRun
from apps.taskq.worker import claim, execute

State = TaskRun.State
pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


def unpublished(kind, payload):
    """A due task the relay must find itself.

    These tests commit for real, so a plain enqueue would publish on commit
    before any relay ran, and the relays would have nothing to race for.
    """
    enqueued = api.enqueue(kind, payload, delay=3600)
    TaskRun.objects.filter(pk=enqueued.id).update(not_before=timezone.now() - timedelta(seconds=1))
    return enqueued.id


def test_twenty_workers_racing_for_one_row_get_one_claim(run_concurrently):
    enqueued = api.enqueue("test.effect", {"label": "x"})
    results, errors = run_concurrently(lambda i: claim(enqueued.id, f"worker-{i}", 60), 20)
    assert errors == [None] * 20
    assert sum(1 for r in results if r is not None) == 1
    assert TaskRun.objects.get(pk=enqueued.id).lease_token == 1


def test_concurrent_duplicate_deliveries_have_one_effect(run_concurrently):
    enqueued = api.enqueue("test.effect", {"label": "race"})
    results, errors = run_concurrently(lambda i: execute(enqueued.id, worker=f"worker-{i}"), 8)
    assert errors == [None] * 8
    assert Counter(results) == {State.SUCCEEDED: 1, "skipped": 7}
    assert kinds.effects("race") == 1


def test_many_requests_for_the_same_expensive_work_create_one_task(run_concurrently):
    def request(i):
        with transaction.atomic():
            return api.enqueue("test.effect", {"label": "sf"}, singleflight_key="extract:job-42")

    results, errors = run_concurrently(request, 40)
    assert errors == [None] * 40
    assert len({r.id for r in results}) == 1
    assert sum(1 for r in results if r.created) == 1
    assert TaskRun.objects.filter(singleflight_key="extract:job-42").count() == 1


def test_a_burst_of_changes_coalesces_into_one_recompute(run_concurrently):
    def change(i):
        with transaction.atomic():
            return api.enqueue("test.effect", {"label": "c"}, coalesce_key="recompute:cand-7", delay=3)

    results, errors = run_concurrently(change, 12)
    assert errors == [None] * 12
    assert TaskRun.objects.filter(coalesce_key="recompute:cand-7").count() == 1


def test_concurrent_relays_send_each_task_exactly_once(broker, run_concurrently):
    ids = {unpublished("test.effect", {"label": f"t{i}"}) for i in range(120)}
    assert broker == []

    def relay(i):
        sent = 0
        while True:
            count = dispatch.relay_once(batch=15)
            if count == 0:
                return sent
            sent += count

    results, errors = run_concurrently(relay, 4)
    assert errors == [None] * 4
    sent_ids = Counter(task_id for task_id, _, _ in broker)
    assert set(sent_ids) == ids
    assert max(sent_ids.values()) == 1, "a task was sent by two relays"
    assert sum(results) == 120


def test_relay_tick_backs_off_when_another_relay_leads(broker):
    unpublished("test.effect", {"label": "x"})
    holding = threading.Event()
    release = threading.Event()

    def leader():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_lock(%s)", [dispatch.RELAY_LOCK_KEY])
                holding.set()
                release.wait(10)
                cursor.execute("SELECT pg_advisory_unlock(%s)", [dispatch.RELAY_LOCK_KEY])
        finally:
            connection.close()

    thread = threading.Thread(target=leader, daemon=True)
    thread.start()
    assert holding.wait(10)
    try:
        assert dispatch.relay_tick() == {"leader": False}
        assert broker == []
    finally:
        release.set()
        thread.join(10)
    assert dispatch.relay_tick()["leader"] is True


def test_workers_draining_a_backlog_run_every_task_once(run_concurrently):
    ids = [api.enqueue("test.effect", {"label": f"b{i}"}).id for i in range(60)]

    def worker(i):
        return [execute(task_id, worker=f"w{i}") for task_id in ids]

    results, errors = run_concurrently(worker, 6)
    assert errors == [None] * 6
    outcomes = Counter(outcome for per_worker in results for outcome in per_worker)
    assert outcomes[State.SUCCEEDED] == 60
    assert all(kinds.effects(f"b{i}") == 1 for i in range(60))
    assert TaskRun.objects.filter(state=State.SUCCEEDED).count() == 60
