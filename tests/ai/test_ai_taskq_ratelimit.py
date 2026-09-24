"""Rate limiting, concurrency caps and circuit breaking, against real Redis.

Skipped, with the reason shown, when Redis isn't running (`make infra`).
"""

import time

import pytest

from apps.taskq.errors import Waiting
from apps.taskq.ratelimit import CircuitBreaker, Semaphore, TokenBucket


def test_a_bucket_grants_its_burst_then_asks_callers_to_wait(redis):
    bucket = TokenBucket("companies-house", rate=1, burst=3)
    assert [bucket.take() for _ in range(3)] == [0.0, 0.0, 0.0]
    wait = bucket.take()
    assert 0 < wait <= 1.0
    with pytest.raises(Waiting) as info:
        bucket.take_or_wait()
    assert info.value.seconds >= 0.5


def test_a_bucket_refills_over_time(redis):
    bucket = TokenBucket("ats-board", rate=20, burst=1)
    assert bucket.take() == 0.0
    assert bucket.take() > 0
    time.sleep(0.12)
    assert bucket.take() == 0.0


@pytest.mark.concurrency
def test_concurrent_takers_never_exceed_the_burst(redis, run_concurrently):
    bucket = TokenBucket("race-host", rate=0.001, burst=5)
    results, errors = run_concurrently(lambda i: bucket.take(), 25)
    assert errors == [None] * 25
    assert sum(1 for wait in results if wait == 0.0) == 5


@pytest.mark.concurrency
def test_a_semaphore_admits_at_most_its_limit(redis, run_concurrently):
    semaphore = Semaphore("workday", limit=3, ttl_seconds=30)
    results, errors = run_concurrently(lambda i: semaphore.acquire(), 12)
    assert errors == [None] * 12
    held = [member for member in results if member]
    assert len(held) == 3

    semaphore.release(held[0])
    assert semaphore.acquire() is not None


def test_a_dead_holder_frees_its_slot_when_it_expires(redis):
    semaphore = Semaphore("short-lived", limit=1, ttl_seconds=0.1)
    assert semaphore.acquire() is not None
    assert semaphore.acquire() is None
    time.sleep(0.15)
    assert semaphore.acquire() is not None


def test_hold_raises_waiting_when_full(redis):
    semaphore = Semaphore("full", limit=1, ttl_seconds=30)
    with semaphore.hold():
        with pytest.raises(Waiting):
            with semaphore.hold():
                pass
    with semaphore.hold():  # released on exit
        pass


def test_the_breaker_opens_after_repeated_failures_and_resets_on_success(redis):
    breaker = CircuitBreaker("kvk-api", threshold=3, open_seconds=60)
    for _ in range(2):
        breaker.record_failure()
    assert breaker.allow()
    breaker.record_failure()
    assert not breaker.allow()
    assert 55 < breaker.retry_in() <= 60
    with pytest.raises(Waiting):
        breaker.check()

    breaker.record_success()
    assert breaker.allow()


def test_one_more_failure_after_the_window_reopens_at_once(redis):
    breaker = CircuitBreaker("flaky", threshold=2, open_seconds=0.1)
    breaker.record_failure()
    breaker.record_failure()
    time.sleep(0.15)
    assert breaker.allow()  # the trial call is allowed
    breaker.record_failure()
    assert not breaker.allow()
