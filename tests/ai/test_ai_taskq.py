"""apps.taskq — single-process behaviour (docs/nasuru-ai/job-queue.md §11).

The race tests are in test_ai_taskq_concurrency.py.
"""

import json
from datetime import timedelta

import ai_task_kinds as kinds
import pytest
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from apps.taskq import api, dispatch, registry
from apps.taskq.errors import Cancelled, LeaseLost, UnknownTaskKind
from apps.taskq.models import EffectLedger, TaskRun
from apps.taskq.worker import TaskContext, claim, execute

State = TaskRun.State
pytestmark = pytest.mark.django_db


def make_due(task_id):
    TaskRun.objects.filter(pk=task_id).update(not_before=timezone.now() - timedelta(seconds=1))


def ctx_for(task_id, claimed):
    token, attempts, max_attempts, payload, kind, owner_id = claimed
    payload = json.loads(payload) if isinstance(payload, str) else payload
    return TaskContext(
        id=task_id,
        kind=kind,
        payload=payload,
        attempts=attempts,
        max_attempts=max_attempts,
        token=token,
        lease_seconds=60,
        owner_id=owner_id,
    )


# --- Registry ------------------------------------------------------------------


def test_a_kind_needs_a_known_queue():
    with pytest.raises(ValueError):
        registry.task("test.bad_queue", queue="nowhere")


def test_two_different_handlers_cannot_share_a_kind():
    with pytest.raises(ValueError):
        registry.task("test.effect")(lambda ctx: None)


def test_enqueueing_an_unregistered_kind_fails_loudly():
    with pytest.raises(UnknownTaskKind):
        api.enqueue("test.never_registered")


# --- Outbox ----------------------------------------------------------------------


def test_a_rolled_back_transaction_leaves_no_task_and_publishes_nothing(
    broker, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        with pytest.raises(RuntimeError):
            with transaction.atomic():
                api.enqueue("test.effect", {"label": "x"})
                raise RuntimeError("the business change failed")
    assert TaskRun.objects.count() == 0
    assert broker == []


def test_a_committed_task_is_published_after_commit(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        enqueued = api.enqueue("test.effect", {"label": "x"})
    assert enqueued.created
    assert [s[0] for s in broker] == [enqueued.id]
    task = TaskRun.objects.get()
    assert (task.state, task.queue, task.max_attempts) == (State.DISPATCHED, "interactive", 3)


def test_a_delayed_task_waits_for_the_relay(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        enqueued = api.enqueue("test.effect", {"label": "x"}, delay=60)
    assert broker == []
    assert dispatch.relay_once() == 0  # not due yet
    make_due(enqueued.id)
    assert dispatch.relay_once() == 1
    assert broker[0][0] == enqueued.id


# --- Execution -------------------------------------------------------------------


def test_a_task_runs_once_and_stores_its_result():
    enqueued = api.enqueue("test.effect", {"label": "run-once"})
    assert execute(enqueued.id) == State.SUCCEEDED
    task = TaskRun.objects.get(pk=enqueued.id)
    assert task.result == {"label": "run-once"}
    assert task.attempts == 1
    assert kinds.effects("run-once") == 1


def test_duplicate_deliveries_have_one_effect():
    enqueued = api.enqueue("test.effect", {"label": "dup"})
    outcomes = [execute(enqueued.id) for _ in range(5)]
    assert outcomes == [State.SUCCEEDED] + ["skipped"] * 4
    assert kinds.effects("dup") == 1


def test_a_missing_task_is_reported_not_raised():
    assert execute("00000000-0000-0000-0000-000000000000") == "missing"


def test_a_task_whose_kind_disappeared_is_dead():
    enqueued = api.enqueue("test.effect", {"label": "x"})
    TaskRun.objects.filter(pk=enqueued.id).update(kind="test.removed_kind")
    assert execute(enqueued.id) == "dead"
    assert TaskRun.objects.get(pk=enqueued.id).state == State.DEAD


def test_progress_is_merged_for_polling_clients():
    enqueued = api.enqueue("test.progress")
    execute(enqueued.id)
    assert TaskRun.objects.get(pk=enqueued.id).progress == {"step": "reading", "done": 2}


# --- Fencing and crash recovery -------------------------------------------------


def test_a_zombie_worker_cannot_write_after_takeover():
    enqueued = api.enqueue("test.effect", {"label": "zombie"})
    first = ctx_for(enqueued.id, claim(enqueued.id, "worker-a", 60))
    TaskRun.objects.filter(pk=enqueued.id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    second = ctx_for(enqueued.id, claim(enqueued.id, "worker-b", 60))
    assert second.token == first.token + 1

    with pytest.raises(LeaseLost):
        first.step("write", lambda: kinds.effect("zombie"))
    with pytest.raises(LeaseLost):
        with first.fenced_atomic():
            pass
    assert kinds.effects("zombie") == 0

    second.step("write", lambda: kinds.effect("zombie"))
    assert kinds.effects("zombie") == 1


def test_a_crash_mid_task_resumes_after_the_last_committed_step():
    enqueued = api.enqueue("test.three_steps", {"label": "crash"})
    ctx = ctx_for(enqueued.id, claim(enqueued.id, "doomed-worker", 60))
    ctx.step("a", lambda: kinds.effect("crash:a"))
    # The worker dies here: no completion, and the lease runs out.
    TaskRun.objects.filter(pk=enqueued.id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))

    assert dispatch.sweep_expired_leases() == 1
    assert TaskRun.objects.get(pk=enqueued.id).state == State.FAILED
    assert execute(enqueued.id) == State.SUCCEEDED

    assert [kinds.effects(f"crash:{s}") for s in "abc"] == [1, 1, 1]
    assert EffectLedger.objects.filter(task_id=enqueued.id).count() == 3
    assert TaskRun.objects.get(pk=enqueued.id).attempts == 2


def test_a_lost_worker_on_the_final_attempt_leaves_a_dead_task():
    enqueued = api.enqueue("test.effect", {"label": "x"})
    TaskRun.objects.filter(pk=enqueued.id).update(
        state=State.RUNNING, attempts=3, lease_expires_at=timezone.now() - timedelta(seconds=1)
    )
    dispatch.sweep_expired_leases()
    task = TaskRun.objects.get(pk=enqueued.id)
    assert task.state == State.DEAD
    assert "worker was lost" in task.error


def test_a_live_lease_is_not_swept():
    enqueued = api.enqueue("test.effect", {"label": "x"})
    claim(enqueued.id, "busy-worker", 60)
    assert dispatch.sweep_expired_leases() == 0
    assert TaskRun.objects.get(pk=enqueued.id).state == State.RUNNING


# --- Retries and dead letters -----------------------------------------------------


def test_transient_failures_retry_with_backoff_then_die():
    enqueued = api.enqueue("test.always_fails")
    assert execute(enqueued.id) == "retry"
    task = TaskRun.objects.get(pk=enqueued.id)
    assert (task.state, task.attempts) == (State.FAILED, 1)
    assert task.not_before > timezone.now()
    assert "boom" in task.error

    assert execute(enqueued.id) == "skipped"  # not due yet
    for expected in ("retry", State.DEAD):
        make_due(enqueued.id)
        assert execute(enqueued.id) == expected
    task.refresh_from_db()
    assert (task.state, task.attempts) == (State.DEAD, 3)
    assert task.finished_at is not None


def test_a_permanent_error_dies_on_the_first_attempt():
    enqueued = api.enqueue("test.permanent")
    assert execute(enqueued.id) == State.DEAD
    assert TaskRun.objects.get(pk=enqueued.id).attempts == 1


def test_llm_errors_are_classified_like_any_other():
    permanent = api.enqueue("test.llm_permanent")
    assert execute(permanent.id) == State.DEAD

    transient = api.enqueue("test.llm_transient")
    assert execute(transient.id) == "retry"
    wait = TaskRun.objects.get(pk=transient.id).not_before - timezone.now()
    assert wait >= timedelta(seconds=99)  # the provider's retry-after is honoured


def test_waiting_does_not_spend_an_attempt():
    enqueued = api.enqueue("test.waits")
    assert execute(enqueued.id) == "waiting"
    task = TaskRun.objects.get(pk=enqueued.id)
    assert (task.state, task.attempts) == (State.FAILED, 0)
    assert timedelta(seconds=25) < task.not_before - timezone.now() <= timedelta(seconds=30)


def test_replaying_a_dead_task_skips_steps_that_committed(django_capture_on_commit_callbacks, broker):
    enqueued = api.enqueue("test.three_steps", {"label": "replay"})
    ctx = ctx_for(enqueued.id, claim(enqueued.id, "w", 60))
    ctx.step("a", lambda: kinds.effect("replay:a"))
    TaskRun.objects.filter(pk=enqueued.id).update(state=State.DEAD, finished_at=timezone.now())

    with django_capture_on_commit_callbacks(execute=True):
        assert api.replay(enqueued.id) is True
    assert broker[-1][0] == enqueued.id
    assert execute(enqueued.id) == State.SUCCEEDED
    assert [kinds.effects(f"replay:{s}") for s in "abc"] == [1, 1, 1]


def test_only_dead_or_cancelled_tasks_can_be_replayed():
    enqueued = api.enqueue("test.effect", {"label": "x"})
    assert api.replay(enqueued.id) is False


def test_replay_refuses_when_an_equivalent_task_is_in_flight():
    first = api.enqueue("test.effect", {"label": "x"}, singleflight_key="k")
    TaskRun.objects.filter(pk=first.id).update(state=State.DEAD)
    api.enqueue("test.effect", {"label": "x"}, singleflight_key="k")
    assert api.replay(first.id) is False


# --- Cancellation -----------------------------------------------------------------


def test_cancelling_a_queued_task_stops_it_now():
    enqueued = api.enqueue("test.effect", {"label": "cancel"})
    assert api.cancel(enqueued.id) is True
    assert execute(enqueued.id) == "skipped"
    assert TaskRun.objects.get(pk=enqueued.id).state == State.CANCELLED
    assert kinds.effects("cancel") == 0


def test_cancelling_a_running_task_stops_it_at_the_next_heartbeat():
    enqueued = api.enqueue("test.heartbeat")
    ctx = ctx_for(enqueued.id, claim(enqueued.id, "w", 60))
    assert api.cancel(enqueued.id) is True
    with pytest.raises(Cancelled):
        ctx.heartbeat()


def test_a_cancelled_task_whose_worker_died_is_closed_out():
    enqueued = api.enqueue("test.heartbeat")
    claim(enqueued.id, "w", 60)
    api.cancel(enqueued.id)
    TaskRun.objects.filter(pk=enqueued.id).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    dispatch.sweep_expired_leases()
    assert TaskRun.objects.get(pk=enqueued.id).state == State.CANCELLED


def test_a_finished_task_cannot_be_cancelled():
    enqueued = api.enqueue("test.effect", {"label": "x"})
    execute(enqueued.id)
    assert api.cancel(enqueued.id) is False


# --- Single-flight and coalescing ----------------------------------------------------


def test_single_flight_joins_work_in_flight_until_it_finishes():
    first = api.enqueue("test.effect", {"label": "sf"}, singleflight_key="extract:job-1")
    second = api.enqueue("test.effect", {"label": "sf"}, singleflight_key="extract:job-1")
    assert first.created and not second.created
    assert first.id == second.id

    claim(first.id, "w", 60)  # still joined while running
    assert api.enqueue("test.effect", {"label": "sf"}, singleflight_key="extract:job-1").id == first.id

    TaskRun.objects.filter(pk=first.id).update(state=State.SUCCEEDED)
    later = api.enqueue("test.effect", {"label": "sf"}, singleflight_key="extract:job-1")
    assert later.created and later.id != first.id


def test_coalescing_joins_an_unstarted_run_but_not_a_running_one():
    first = api.enqueue("test.effect", {"label": "c"}, coalesce_key="recompute:cand-1")
    assert api.enqueue("test.effect", {"label": "c"}, coalesce_key="recompute:cand-1").id == first.id

    claim(first.id, "w", 60)  # it has read its inputs now
    follow_up = api.enqueue("test.effect", {"label": "c"}, coalesce_key="recompute:cand-1")
    assert follow_up.created and follow_up.id != first.id
    assert api.enqueue("test.effect", {"label": "c"}, coalesce_key="recompute:cand-1").id == follow_up.id


def test_single_flight_and_coalesce_keys_are_exclusive():
    with pytest.raises(ValueError):
        api.enqueue("test.effect", singleflight_key="a", coalesce_key="b")


# --- Relay -----------------------------------------------------------------------------


def test_the_relay_resends_tasks_the_broker_lost(broker, django_capture_on_commit_callbacks):
    with django_capture_on_commit_callbacks(execute=True):
        enqueued = api.enqueue("test.effect", {"label": "lost"})
    broker.clear()

    assert dispatch.relay_once() == 0  # dispatched moments ago: give the worker time
    TaskRun.objects.filter(pk=enqueued.id).update(dispatched_at=timezone.now() - timedelta(minutes=2))
    assert dispatch.relay_once() == 1  # Redis lost it; send again
    assert broker[0][0] == enqueued.id


def test_the_relay_sends_due_retries(broker):
    enqueued = api.enqueue("test.always_fails")
    execute(enqueued.id)
    make_due(enqueued.id)
    assert dispatch.relay_once() == 1
    assert TaskRun.objects.get(pk=enqueued.id).state == State.DISPATCHED


def test_ingest_waits_while_interactive_work_is_backed_up(broker, settings):
    settings.TASKQ_INTERACTIVE_LAG_LIMIT_SECONDS = 5
    user_work = api.enqueue("test.effect", {"label": "x"})
    catch_up = api.enqueue("test.ingest")
    TaskRun.objects.filter(pk=user_work.id).update(not_before=timezone.now() - timedelta(seconds=30))

    dispatch.relay_once()
    assert [s[0] for s in broker] == [user_work.id]
    assert TaskRun.objects.get(pk=catch_up.id).state == State.PENDING


def test_the_relay_orders_by_priority(broker):
    low = api.enqueue("test.effect", {"label": "low"}, priority=8)
    high = api.enqueue("test.effect", {"label": "high"}, priority=1)
    dispatch.relay_once()
    assert [s[0] for s in broker] == [high.id, low.id]
    assert broker[0][2] == 1


def test_a_failing_broker_does_not_lose_the_task(monkeypatch):
    def down(*args):
        raise ConnectionError("redis is down")

    monkeypatch.setattr(dispatch, "send_to_broker", down)
    enqueued = api.enqueue("test.effect", {"label": "x"})
    assert dispatch.publish(enqueued.id) is False
    assert TaskRun.objects.get(pk=enqueued.id).state == State.DISPATCHED  # the relay will resend


def test_relay_tick_runs_when_it_holds_the_lock(broker):
    api.enqueue("test.effect", {"label": "x"})
    outcome = dispatch.relay_tick()
    assert outcome["leader"] is True
    assert outcome["sent"] == 1


def test_the_relay_command_runs_one_pass(broker, capsys):
    api.enqueue("test.effect", {"label": "x"})
    call_command("taskq_relay", "--once")
    assert "sent=1" in capsys.readouterr().out


def test_drain_runs_everything_ready():
    api.enqueue("test.effect", {"label": "d1"})
    api.enqueue("test.effect", {"label": "d2"})
    api.enqueue("test.effect", {"label": "later"}, delay=60)
    assert api.drain() == 2
    assert kinds.effects("d1") == kinds.effects("d2") == 1
    assert kinds.effects("later") == 0


# --- Retention ------------------------------------------------------------------------


def test_prune_keeps_recent_rows_and_dead_letters_longer():
    old = timezone.now() - timedelta(days=30)
    succeeded = api.enqueue("test.effect", {"label": "a"})
    dead = api.enqueue("test.effect", {"label": "b"})
    recent = api.enqueue("test.effect", {"label": "c"})
    TaskRun.objects.filter(pk=succeeded.id).update(state=State.SUCCEEDED, finished_at=old)
    TaskRun.objects.filter(pk=dead.id).update(state=State.DEAD, finished_at=old)
    TaskRun.objects.filter(pk=recent.id).update(state=State.SUCCEEDED, finished_at=timezone.now())

    assert dispatch.prune() == {"succeeded": 1, "dead": 0}
    assert set(TaskRun.objects.values_list("pk", flat=True)) == {dead.id, recent.id}


def test_the_built_in_ping_answers():
    enqueued = api.enqueue("taskq.ping")
    assert execute(enqueued.id) == State.SUCCEEDED
    assert TaskRun.objects.get(pk=enqueued.id).result["pong"] is True
