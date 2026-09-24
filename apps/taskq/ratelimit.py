"""Being a polite client of other people's servers (docs/nasuru-ai/job-queue.md §10.3).

Three tools, all in Redis so every worker process shares one view:

* :class:`TokenBucket` — requests per second per host. The check and the take
  are one Lua script, so two workers can never both take the last token.
* :class:`Semaphore` — at most N requests in flight per host. Members expire, so
  a worker that dies mid-request frees its slot on its own.
* :class:`CircuitBreaker` — after repeated failures, stop calling a source for a
  while instead of burning every task's attempts against it.

Each returns a wait time rather than sleeping; a task handler turns that into
:class:`apps.taskq.errors.Waiting`, which reschedules without spending an attempt.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from functools import lru_cache

from django.conf import settings

from .errors import Waiting

_TOKEN_BUCKET_LUA = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local cost = tonumber(ARGV[3])
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local data = redis.call('HMGET', key, 'tokens', 'ts')
local tokens = tonumber(data[1])
local ts = tonumber(data[2])
if tokens == nil then tokens = burst end
if ts == nil then ts = now end
local elapsed = math.max(0, now - ts) / 1000
tokens = math.min(burst, tokens + elapsed * rate)
local wait = 0
if tokens >= cost then
  tokens = tokens - cost
else
  wait = (cost - tokens) / rate
end
redis.call('HSET', key, 'tokens', tostring(tokens), 'ts', tostring(now))
redis.call('PEXPIRE', key, math.ceil(burst / rate * 1000) + 1000)
return tostring(wait)
"""  # noqa: S105 - a Lua script, not a credential

_SEMAPHORE_ACQUIRE_LUA = """
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local member = ARGV[3]
local t = redis.call('TIME')
local now = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', key, '-inf', now)
if redis.call('ZCARD', key) < limit then
  redis.call('ZADD', key, now + ttl, member)
  redis.call('PEXPIRE', key, ttl + 1000)
  return 1
end
return 0
"""


@lru_cache(maxsize=4)
def _client(url: str):
    import redis

    return redis.Redis.from_url(url, socket_timeout=2, socket_connect_timeout=2)


def get_redis():
    url = getattr(settings, "TASKQ_REDIS_URL", "") or getattr(settings, "CELERY_BROKER_URL", "")
    return _client(url)


def _key(*parts: str) -> str:
    prefix = getattr(settings, "TASKQ_REDIS_PREFIX", "taskq:")
    return prefix + ":".join(parts)


class TokenBucket:
    """``rate`` tokens per second, up to ``burst`` saved up."""

    def __init__(self, name: str, rate: float, burst: int, redis=None):
        if rate <= 0 or burst < 1:
            raise ValueError("rate must be positive and burst at least 1")
        self.key = _key("bucket", name)
        self.rate = rate
        self.burst = burst
        self._redis = redis

    @property
    def redis(self):
        return self._redis or get_redis()

    def take(self, cost: int = 1) -> float:
        """Take ``cost`` tokens. Returns 0.0 if granted, else seconds to wait.

        A refused take consumes nothing, so waiting callers don't starve each
        other: they come back after the wait and try again.
        """
        wait = float(self.redis.eval(_TOKEN_BUCKET_LUA, 1, self.key, self.rate, self.burst, cost))
        return wait

    def take_or_wait(self, cost: int = 1) -> None:
        """For task handlers: take, or raise :class:`Waiting` for the wait."""
        wait = self.take(cost)
        if wait > 0:
            raise Waiting(wait, f"rate limit {self.key}")


class Semaphore:
    """At most ``limit`` holders at once; each hold expires after ``ttl``."""

    def __init__(self, name: str, limit: int, ttl_seconds: float = 120, redis=None):
        self.key = _key("sem", name)
        self.limit = limit
        self.ttl_ms = int(ttl_seconds * 1000)
        self._redis = redis

    @property
    def redis(self):
        return self._redis or get_redis()

    def acquire(self) -> str | None:
        member = uuid.uuid4().hex
        ok = self.redis.eval(_SEMAPHORE_ACQUIRE_LUA, 1, self.key, self.limit, self.ttl_ms, member)
        return member if int(ok) == 1 else None

    def release(self, member: str) -> None:
        self.redis.zrem(self.key, member)

    @contextmanager
    def hold(self, wait_seconds: float = 2.0):
        """Hold a slot for the ``with`` block, or raise :class:`Waiting`."""
        member = self.acquire()
        if member is None:
            raise Waiting(wait_seconds, f"concurrency limit {self.key}")
        try:
            yield
        finally:
            self.release(member)


class CircuitBreaker:
    """Open after ``threshold`` consecutive failures; stay open ``open_seconds``.

    After the window passes, calls are allowed again. The failure count is kept
    until a success resets it, so one more failure reopens the circuit at once
    (a half-open trial without a separate state).
    """

    def __init__(self, name: str, threshold: int = 5, open_seconds: float = 300, redis=None):
        self.key = _key("breaker", name)
        self.threshold = threshold
        self.open_seconds = open_seconds
        self._redis = redis

    @property
    def redis(self):
        return self._redis or get_redis()

    def retry_in(self) -> float:
        """Seconds until calls are allowed again; 0.0 when closed."""
        opened_until = self.redis.hget(self.key, "opened_until")
        if not opened_until:
            return 0.0
        return max(0.0, float(opened_until) - time.time())

    def allow(self) -> bool:
        return self.retry_in() == 0.0

    def check(self) -> None:
        """For task handlers: raise :class:`Waiting` while the circuit is open."""
        wait = self.retry_in()
        if wait > 0:
            raise Waiting(wait, f"circuit open {self.key}")

    def record_success(self) -> None:
        self.redis.delete(self.key)

    def record_failure(self) -> None:
        failures = self.redis.hincrby(self.key, "failures", 1)
        if failures >= self.threshold:
            self.redis.hset(self.key, "opened_until", str(time.time() + self.open_seconds))
        self.redis.expire(self.key, int(self.open_seconds * 4) + 60)
