"""Two phones finishing one upload, and one chunk sent twice at once: one
document, one part, and the first data key wins for a new candidate."""

import hashlib

import pytest
from django.contrib.auth import get_user_model

from apps.candidates import services, uploads, vault
from apps.candidates.models import CandidateDocument, CandidateKey, UploadPart

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def candidate():
    user = get_user_model().objects.create_user(email="v@example.com", password="pass-word-1234")
    return services.get_or_create_candidate(user)


def test_racing_completions_make_one_document(run_concurrently, candidate):
    content = b"%PDF-1.4\n" + b"z" * 500
    session = uploads.open_session(
        candidate,
        kind="passport_bio",
        filename="p.pdf",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    uploads.put_chunk(candidate, session.pk, 0, content)
    results, errors = run_concurrently(lambda i: uploads.complete(candidate, session.pk), 4)
    assert errors == [None] * 4
    assert CandidateDocument.objects.count() == 1
    assert sum(created for _, created in results) == 1


def test_a_chunk_sent_twice_at_once_is_one_part(run_concurrently, candidate):
    content = b"%PDF-1.4\n" + b"z" * 500
    session = uploads.open_session(
        candidate,
        kind="passport_bio",
        filename="p.pdf",
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest(),
    )
    _, errors = run_concurrently(lambda i: uploads.put_chunk(candidate, session.pk, 0, content), 4)
    assert errors == [None] * 4
    assert UploadPart.objects.count() == 1


def test_a_new_candidates_data_key_is_created_once(run_concurrently, candidate):
    blobs, errors = run_concurrently(lambda i: vault.encrypt(candidate, b"same key for all"), 5)
    assert errors == [None] * 5
    assert CandidateKey.objects.count() == 1
    assert all(vault.decrypt(candidate, blob) == b"same key for all" for blob in blobs)
