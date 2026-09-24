"""Envelope encryption for every file a candidate owns (M5-1, D5).

Each candidate has one random 256-bit **data key**, stored only *wrapped*
(encrypted) by the **master key** from the environment. Files are encrypted
with AES-256-GCM under the data key before they reach storage, bound to the
candidate by the associated data, so a file copied to another candidate's
prefix won't decrypt.

Why envelope encryption: a leaked bucket is ciphertext; rotating the master key
means re-wrapping one small key per candidate, not re-encrypting every file;
and deleting a candidate's wrapped key makes every copy of their files, in
every backup, unreadable at once (crypto-shredding, B21).

Blob format: ``NVLT1`` + 12-byte nonce + ciphertext-and-tag. Files stored
before the vault existed have no prefix and are read as they are.
"""

from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction

MAGIC = b"NVLT1"
NONCE = 12


class Shredded(Exception):
    """The candidate's data key was destroyed: their files can't be read."""


DERIVED_ID = "derived-dev"


def _masters() -> dict[str, bytes]:
    """Every master key this process can use, by id."""
    keys = {}
    configured = getattr(settings, "VAULT_MASTER_KEY", "")
    if configured:
        raw = base64.b64decode(configured)
        if len(raw) != 32:
            raise ImproperlyConfigured("VAULT_MASTER_KEY must be base64 of exactly 32 bytes.")
        keys[getattr(settings, "VAULT_MASTER_KEY_ID", "v1")] = raw
    # Rotation: old keys stay readable ("v1:<base64>,v2:<base64>") until every
    # data key has been re-wrapped with the current one (see ``rewrap``).
    for entry in filter(None, (getattr(settings, "VAULT_PREVIOUS_MASTER_KEYS", "") or "").split(",")):
        key_id, _, value = entry.strip().partition(":")
        keys.setdefault(key_id, base64.b64decode(value))
    if getattr(settings, "VAULT_ALLOW_DERIVED_KEY", False):
        keys[DERIVED_ID] = HKDF(
            algorithm=hashes.SHA256(), length=32, salt=b"nasuru-vault-dev", info=b"master"
        ).derive(settings.SECRET_KEY.encode())
    return keys


def _current_master() -> tuple[str, bytes]:
    """The key new data keys are wrapped with: the configured one if there is one."""
    keys = _masters()
    configured_id = getattr(settings, "VAULT_MASTER_KEY_ID", "v1")
    if configured_id in keys:
        return configured_id, keys[configured_id]
    if DERIVED_ID in keys:
        return DERIVED_ID, keys[DERIVED_ID]
    raise ImproperlyConfigured(
        "VAULT_MASTER_KEY is not set. Generate one with:\n"
        '  python -c "import os, base64; print(base64.b64encode(os.urandom(32)).decode())"'
    )


def _data_key(candidate) -> bytes:
    """The candidate's data key, created on first use (one per candidate, race-safe)."""
    from .models import CandidateKey

    key = CandidateKey.objects.filter(candidate_id=candidate.pk).first()
    if key is None:
        key_id, current = _current_master()
        dek, nonce = AESGCM.generate_key(bit_length=256), os.urandom(NONCE)
        wrapped = nonce + AESGCM(current).encrypt(nonce, dek, str(candidate.pk).encode())
        try:
            with transaction.atomic():
                key = CandidateKey.objects.create(
                    candidate_id=candidate.pk, wrapped_key=wrapped, master_key_id=key_id
                )
        except IntegrityError:
            key = CandidateKey.objects.get(candidate_id=candidate.pk)
    if key.shredded_at is not None:
        raise Shredded(f"Candidate {candidate.pk}'s documents were erased.")
    master = _masters().get(key.master_key_id)
    if master is None:
        raise ImproperlyConfigured(f"Master key {key.master_key_id!r} isn't available to this process.")
    wrapped = bytes(key.wrapped_key)
    return AESGCM(master).decrypt(wrapped[:NONCE], wrapped[NONCE:], str(candidate.pk).encode())


def encrypt(candidate, plaintext: bytes) -> bytes:
    nonce = os.urandom(NONCE)
    return MAGIC + nonce + AESGCM(_data_key(candidate)).encrypt(nonce, plaintext, str(candidate.pk).encode())


def decrypt(candidate, blob: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        return blob  # stored before the vault: plain
    body = blob[len(MAGIC) :]
    return AESGCM(_data_key(candidate)).decrypt(body[:NONCE], body[NONCE:], str(candidate.pk).encode())


def save(field_file, name: str, candidate, plaintext: bytes) -> None:
    """Encrypt and store into a ``FileField`` (without saving the model)."""
    field_file.save(name, ContentFile(encrypt(candidate, plaintext)), save=False)


def read(field_file, candidate) -> bytes:
    with field_file.open("rb") as handle:
        return decrypt(candidate, handle.read())


def is_encrypted(field_file) -> bool:
    with field_file.open("rb") as handle:
        return handle.read(len(MAGIC)) == MAGIC


def rewrap(candidate) -> bool:
    """Re-wrap the candidate's data key with the current master key. The files
    don't change: that's the point of envelope encryption."""
    from .models import CandidateKey

    key = CandidateKey.objects.filter(candidate_id=candidate.pk, shredded_at__isnull=True).first()
    current_id, current = _current_master()
    if key is None or key.master_key_id == current_id:
        return False
    dek, nonce = _data_key(candidate), os.urandom(NONCE)
    key.wrapped_key = nonce + AESGCM(current).encrypt(nonce, dek, str(candidate.pk).encode())
    key.master_key_id = current_id
    key.save(update_fields=["wrapped_key", "master_key_id"])
    return True


def shred(candidate) -> bool:
    """Destroy the candidate's data key (B21). Irreversible by design."""
    from django.utils import timezone

    from .models import CandidateKey

    return bool(
        CandidateKey.objects.filter(candidate_id=candidate.pk, shredded_at__isnull=True).update(
            wrapped_key=b"", shredded_at=timezone.now()
        )
    )
