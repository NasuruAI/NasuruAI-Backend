"""``Idempotency-Key`` support for API writes (docs/nasuru-ai/architecture.md §8).

A phone on a Nigerian mobile network regularly sends a request, loses the
response, and retries. Without a key, the retry pays twice or moves a card twice.
With one, the retry gets the first response back.

How it stays correct under concurrency, without a lock of our own:

1. The record is inserted in the **same transaction** as the view's writes.
2. Two concurrent requests with the same key both try to insert. Postgres makes
   the second wait on the unique index until the first commits or rolls back.
3. If the first commits, the second sees the stored response and replays it. If
   the first rolls back (the view raised, or DRF marked the request for rollback
   on an error response), the record disappears with it, and the second request
   runs for real.

So a response is replayed only if its effects were committed.
"""

from __future__ import annotations

import functools
import hashlib
import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db import IntegrityError, transaction
from rest_framework import status
from rest_framework.response import Response

from .models import IdempotencyRecord

HEADER = "Idempotency-Key"
MAX_KEY_LENGTH = 128


def _request_hash(request) -> str:
    try:
        body = json.dumps(request.data, sort_keys=True, default=str)
    except Exception:  # pragma: no cover - DRF data is always serialisable here
        body = ""
    raw = f"{request.method}\n{request.path}\n{body}"
    return hashlib.sha256(raw.encode()).hexdigest()


def _storable(data):
    """The response body as plain JSON. Views may return datetimes, UUIDs or
    Decimals, which DRF's renderer handles but a JSONField does not."""
    if not isinstance(data, (dict, list)):
        return None
    return json.loads(json.dumps(data, cls=DjangoJSONEncoder))


def _error(detail: str, code: str, http_status: int) -> Response:
    return Response({"detail": detail, "code": code}, status=http_status)


def idempotent(required: bool = False):
    """Decorate a DRF view method (``post``, ``put``, ``patch``, ``delete``).

    ``required=True`` rejects requests without a key; use it for anything that
    moves money or sends a message.
    """

    def decorator(view_method):
        @functools.wraps(view_method)
        def wrapper(self, request, *args, **kwargs):
            key = request.headers.get(HEADER, "").strip()
            if not key:
                if required:
                    return _error(f"The {HEADER} header is required.", "idempotency_key_required", 400)
                return view_method(self, request, *args, **kwargs)
            if len(key) > MAX_KEY_LENGTH:
                return _error(f"{HEADER} is too long.", "idempotency_key_invalid", 400)
            if not request.user or not request.user.is_authenticated:
                return view_method(self, request, *args, **kwargs)

            fingerprint = _request_hash(request)
            with transaction.atomic():
                existing = IdempotencyRecord.objects.filter(user=request.user, key=key).first()
                if existing is not None:
                    return _replay(existing, request, fingerprint)

                response = view_method(self, request, *args, **kwargs)
                if response.status_code >= 500:
                    return response
                try:
                    with transaction.atomic():
                        IdempotencyRecord.objects.create(
                            user=request.user,
                            key=key,
                            method=request.method,
                            path=request.path[:512],
                            request_hash=fingerprint,
                            response_status=response.status_code,
                            response_body=_storable(response.data),
                        )
                except IntegrityError:
                    # A concurrent request with the same key committed first.
                    # Read its record now: once this block is marked for
                    # rollback, Django refuses further queries in it.
                    winner = IdempotencyRecord.objects.filter(user=request.user, key=key).first()
                    # Our own writes must not stand next to the winner's.
                    transaction.set_rollback(True)
                    if winner is None:  # pragma: no cover - the winner just committed
                        return _error("Please retry.", "idempotency_conflict", status.HTTP_409_CONFLICT)
                    return _replay(winner, request, fingerprint)
                return response

        return wrapper

    return decorator


def _replay(record: IdempotencyRecord, request, fingerprint: str) -> Response:
    if record.request_hash != fingerprint:
        return _error(
            f"This {HEADER} was already used for a different request.",
            "idempotency_key_reused",
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    response = Response(record.response_body, status=record.response_status)
    response["Idempotent-Replayed"] = "true"
    return response
