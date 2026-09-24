"""Resumable uploads for bad connections (M5-1).

A 12 MB scan over a Lagos mobile connection often drops halfway. So the app:

1. opens a session with the file's size and SHA-256;
2. sends chunks (``PUT …/chunks/<n>/``), in any order, each idempotent;
3. after a drop, asks which chunks arrived and sends only the rest;
4. completes: the server joins the chunks, checks the size and the SHA-256,
   and stores the file through the vault like any other document.

Chunks are encrypted at rest too (they are pieces of a passport). They go
straight to the server, not to the bucket, because the server encrypts
before anything is stored. Sessions expire after 24 hours and their chunks are
deleted.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import services, vault
from .models import CandidateDocument, UploadPart, UploadSession

CHUNK_SIZE = 1024 * 1024  # 1 MB: small enough to finish between drops
SESSION_LIFETIME = timedelta(hours=24)


class UploadError(services.ProfileError):
    code = "upload_error"


def open_session(candidate, *, kind: str, filename: str, size_bytes: int, sha256: str) -> UploadSession:
    if kind not in CandidateDocument.Kind.values:
        raise UploadError(f"Unknown document kind {kind!r}.")
    if size_bytes <= 0:
        raise UploadError("The file is empty.")
    if size_bytes > services.MAX_UPLOAD_BYTES:
        raise UploadError(f"This file is {size_bytes / 1024 / 1024:.1f} MB. The limit is 15 MB.")
    if len(sha256) != 64 or any(c not in "0123456789abcdef" for c in sha256.lower()):
        raise UploadError("Send the file's SHA-256 as 64 hex characters.")
    return UploadSession.objects.create(
        candidate=candidate,
        kind=kind,
        filename=filename[:255],
        size_bytes=size_bytes,
        sha256=sha256.lower(),
        chunk_size=CHUNK_SIZE,
        expires_at=timezone.now() + SESSION_LIFETIME,
    )


def _open(candidate, session_id) -> UploadSession:
    session = UploadSession.objects.filter(pk=session_id, candidate=candidate).first()
    if session is None:
        raise UploadSession.DoesNotExist
    if session.status == UploadSession.Status.OPEN and session.expires_at < timezone.now():
        raise UploadError("This upload expired. Start again.")
    return session


def received(session: UploadSession) -> list[int]:
    return sorted(session.parts.values_list("index", flat=True))


def put_chunk(candidate, session_id, index: int, data: bytes) -> list[int]:
    session = _open(candidate, session_id)
    if session.status != UploadSession.Status.OPEN:
        raise UploadError("This upload is already complete.")
    if not 0 <= index < session.total_chunks:
        raise UploadError(f"Chunk {index} is out of range (0–{session.total_chunks - 1}).")
    last = index == session.total_chunks - 1
    expected = session.size_bytes - index * session.chunk_size if last else session.chunk_size
    if len(data) != expected:
        raise UploadError(f"Chunk {index} should be {expected} bytes, not {len(data)}.")
    part = UploadPart(session=session, index=index, size_bytes=len(data))
    vault.save(part.file, f"{index}.part", candidate, data)
    try:
        with transaction.atomic():
            part.save()
    except IntegrityError:
        part.file.delete(save=False)  # a resend of a chunk we already have: keep the first
    return received(session)


def complete(candidate, session_id, *, owner=None) -> tuple[CandidateDocument, bool]:
    with transaction.atomic():
        session = UploadSession.objects.select_for_update().filter(pk=session_id, candidate=candidate).first()
        if session is None:
            raise UploadSession.DoesNotExist
        if session.status == UploadSession.Status.COMPLETE and session.document is not None:
            return session.document, False  # completing twice is one document
        if session.expires_at < timezone.now():
            raise UploadError("This upload expired. Start again.")
        parts = list(session.parts.order_by("index"))
        missing = sorted(set(range(session.total_chunks)) - {part.index for part in parts})
        if missing:
            raise UploadError(f"Still waiting for chunks {missing[:20]}.")
        content = b"".join(vault.read(part.file, candidate) for part in parts)
        if len(content) != session.size_bytes or hashlib.sha256(content).hexdigest() != session.sha256:
            _discard(session)
            session.status = UploadSession.Status.EXPIRED
            session.save(update_fields=["status", "updated_at"])
            raise UploadError("The file didn't arrive intact (checksum mismatch). Upload it again.")
        added = services.add_document(
            candidate, SimpleUploadedFile(session.filename, content), session.kind, owner=owner
        )
        session.status, session.document = UploadSession.Status.COMPLETE, added.document
        session.save(update_fields=["status", "document", "updated_at"])
        _discard(session)
    return added.document, added.created


def _discard(session: UploadSession) -> None:
    for part in session.parts.all():
        part.file.delete(save=False)
    session.parts.all().delete()


def expire_stale() -> int:
    """Beat, hourly: drop sessions nobody finished, with their chunks."""
    stale = UploadSession.objects.filter(status=UploadSession.Status.OPEN, expires_at__lt=timezone.now())
    count = 0
    for session in stale:
        _discard(session)
        session.status = UploadSession.Status.EXPIRED
        session.save(update_fields=["status", "updated_at"])
        count += 1
    return count
