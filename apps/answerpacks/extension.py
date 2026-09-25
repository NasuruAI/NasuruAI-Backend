"""The browser extension's side of the API (M3-9, US-304).

**Pairing.** A signed-in candidate asks for a 6-digit code (5 minutes, one use,
stored only as a hash). The extension exchanges it for a **scoped token**
(stored only as a hash; shown once). A new code replaces any unused one.

**Least privilege by construction.** The token is accepted *only* by the
extension's own endpoints (their ``authentication_classes``), so every other
endpoint (documents, payments, the profile) simply doesn't recognise it. On
top of that each endpoint names the scope it needs.

**Matching.** The extension sends the fields it sees (labels, types, options,
never what the candidate typed). Each is matched to the candidate's answer pack
for that job by label; the rest are classified and answered from the profile
without a model, exactly as a pack would. Sensitive fields stay "you answer";
password, card and one-time-code fields are dropped even if sent.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta
from difflib import SequenceMatcher
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.extensions import OpenApiAuthenticationExtension
from rest_framework import authentication, exceptions, permissions

from apps.candidates import services as candidate_services
from apps.jobs.models import Job

from . import classify, fill
from .models import EXTENSION_SCOPES, Answer, AnswerPack, ExtensionPairing, ExtensionToken, FormField

CODE_LIFETIME = timedelta(minutes=5)
TOKEN_LIFETIME = timedelta(days=90)
KEYWORD = "Extension"
_FORBIDDEN = re.compile(
    r"password|passcode|\bpin\b|card number|\bcvv\b|\bcvc\b|security code|one[- ]time|\botp\b|verification code",
    re.I,
)


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


# ---------------------------------------------------------------------------
# Pairing and tokens
# ---------------------------------------------------------------------------


def new_pairing_code(user) -> str:
    """A fresh code; any unused earlier one stops working."""
    now = timezone.now()
    with transaction.atomic():
        ExtensionPairing.objects.filter(user=user, used_at__isnull=True).update(expires_at=now)
        for _ in range(10):
            code = f"{secrets.randbelow(10**6):06d}"
            # Codes are looked up by hash alone, so two live ones must never collide.
            if not ExtensionPairing.objects.filter(
                code_hash=_hash(code), used_at__isnull=True, expires_at__gt=now
            ).exists():
                ExtensionPairing.objects.create(
                    user=user, code_hash=_hash(code), expires_at=now + CODE_LIFETIME
                )
                return code
    raise RuntimeError("Couldn't find a free pairing code.")


class PairingFailed(Exception):
    code = "pairing_failed"


def pair(code: str, device_label: str = "") -> tuple[ExtensionToken, str]:
    """Exchange a code for a token. Returns ``(token_row, raw_token)``; the raw
    token is never stored and can't be shown again."""
    code = (code or "").strip()
    now = timezone.now()
    with transaction.atomic():
        pairing = (
            ExtensionPairing.objects.select_for_update()
            .filter(code_hash=_hash(code), used_at__isnull=True, expires_at__gt=now)
            .first()
        )
        if pairing is None or not re.fullmatch(r"\d{6}", code):
            raise PairingFailed(
                "That code didn't work. Codes last five minutes and work once: get a new one in Settings."
            )
        pairing.used_at = now
        pairing.save(update_fields=["used_at", "updated_at"])
        raw = secrets.token_urlsafe(32)
        token = ExtensionToken.objects.create(
            user=pairing.user,
            token_hash=_hash(raw),
            prefix=raw[:8],
            device_label=device_label[:80],
            scopes=list(EXTENSION_SCOPES),
            expires_at=now + TOKEN_LIFETIME,
        )
    return token, raw


def revoke(user, token_id) -> bool:
    return bool(
        ExtensionToken.objects.filter(pk=token_id, user=user, revoked_at__isnull=True).update(
            revoked_at=timezone.now(), updated_at=timezone.now()
        )
    )


class ExtensionTokenAuthentication(authentication.BaseAuthentication):
    """``Authorization: Extension <token>``. Used only by extension endpoints."""

    def authenticate(self, request):
        header = authentication.get_authorization_header(request).decode("latin-1")
        keyword, _, raw = header.partition(" ")
        if keyword != KEYWORD or not raw:
            return None
        token = ExtensionToken.objects.select_related("user").filter(token_hash=_hash(raw.strip())).first()
        if token is None or not token.is_active or not token.user.is_active:
            raise exceptions.AuthenticationFailed(
                "This extension is no longer paired. Pair it again from Settings."
            )
        now = timezone.now()
        if token.last_used_at is None or token.last_used_at < now - timedelta(minutes=1):
            ExtensionToken.objects.filter(pk=token.pk).update(last_used_at=now)
        return token.user, token

    def authenticate_header(self, request):
        return KEYWORD


class HasScope(permissions.BasePermission):
    """The view's ``required_scope`` must be on the extension token."""

    def has_permission(self, request, view):
        token = request.auth
        return isinstance(token, ExtensionToken) and getattr(view, "required_scope", None) in token.scopes


# ---------------------------------------------------------------------------
# Matching the page's fields
# ---------------------------------------------------------------------------


def _norm_url(url: str) -> str:
    parts = urlsplit(url if "://" in url else f"https://{url}")
    return f"{(parts.hostname or '').lower().removeprefix('www.')}{parts.path.rstrip('/')}"


def find_job(url: str) -> Job | None:
    """The job this application page belongs to, by its apply or listing URL,
    or by the ATS posting id in the path."""
    if not url:
        return None
    from apps.ingestion.models import RawPosting

    page = _norm_url(url)
    host = page.split("/", 1)[0]
    # Jobs on this host: by the job's own apply domain, or any of its postings' URLs.
    via_postings = RawPosting.objects.filter(
        Q(apply_url__icontains=host) | Q(listing_url__icontains=host)
    ).values("jobs__job")
    jobs = (
        Job.objects.filter(closed_at__isnull=True)
        .filter(Q(apply_domain=host) | Q(pk__in=via_postings))
        .prefetch_related("sources__posting__feed")
        .distinct()[:500]
    )
    for job in jobs:
        urls = [job.apply_url] + [
            u for s in job.sources.all() for u in (s.posting.apply_url, s.posting.listing_url)
        ]
        if any(u and (page == _norm_url(u) or page.startswith(_norm_url(u) + "/")) for u in urls):
            return job
        # Embedded forms carry the ids in the query ("…/embed/job_app?for=acme&token=4012345").
        full = url.lower()
        for source in job.sources.all():
            posting = source.posting
            if (
                posting.external_id
                and posting.external_id.lower() in full
                and posting.feed.identifier.lower() in full
            ):
                return job
    return None


def _label_key(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9 ]+", " ", (text or "").lower().replace("*", "")).split())


def _best_answer(label: str, answers: list[Answer]) -> Answer | None:
    wanted = _label_key(label)
    best, score = None, 0.0
    for answer in answers:
        ratio = SequenceMatcher(None, wanted, _label_key(answer.field.label)).ratio()
        if ratio > score:
            best, score = answer, ratio
    return best if score >= 0.82 else None


def match(user, *, url: str, fields: list[dict]) -> dict:
    candidate = candidate_services.get_or_create_candidate(user)
    job = find_job(url)
    pack = None
    if job is not None:
        pack = (
            AnswerPack.objects.filter(candidate=candidate, job=job, status=AnswerPack.Status.READY)
            .order_by("-profile_version")
            .first()
        )
    answers = list(pack.answers.select_related("field")) if pack else []
    # No known job: the candidate's own facts still answer the factual fields.
    profile = fill.build_profile(candidate, job or Job(country=""))

    results, dropped = [], 0
    for index, raw in enumerate(fields[:200]):
        label, field_type = str(raw.get("label") or "")[:1000], str(raw.get("type") or "text")
        if (
            field_type == "password"
            or _FORBIDDEN.search(label)
            or _FORBIDDEN.search(str(raw.get("autocomplete") or ""))
        ):
            dropped += 1
            continue
        key = str(raw.get("key") or index)
        matched = _best_answer(label, answers)
        if matched is not None:
            results.append(
                {
                    "key": key,
                    "kind": matched.kind,
                    "value": matched.value,
                    "source": matched.source,
                    "guidance": matched.guidance,
                    "flagged": matched.flagged and not matched.edited,
                    "from": "pack",
                    "fillable": matched.kind in (Answer.Kind.FILLED, Answer.Kind.WRITTEN)
                    and bool(matched.value),
                }
            )
            continue
        field_type = field_type if field_type in FormField.Type.values else FormField.Type.TEXT
        item = FormField(
            key=key[:200],
            label=label,
            field_type=field_type,
            options=raw.get("options") or [],
            max_length=raw.get("max_length"),
            category=classify.classify(label, key, field_type),
        )
        answer = fill.answer(item, profile)
        if answer is None:  # a written answer: that's what a pack is for
            results.append(
                {
                    "key": key,
                    "kind": "needs_pack",
                    "value": "",
                    "source": "",
                    "flagged": False,
                    "from": "live",
                    "guidance": "Create an answer pack for this job to get a written answer from your profile.",
                    "fillable": False,
                }
            )
        else:
            results.append(
                {
                    "key": key,
                    **{k: answer[k] for k in ("kind", "value", "source", "guidance")},
                    "flagged": False,
                    "from": "live",
                    "fillable": answer["kind"] == Answer.Kind.FILLED and bool(answer["value"]),
                }
            )
    return {
        "job": None
        if job is None
        else {
            "id": str(job.pk),
            "title": job.title,
            "employer": job.employer.name,
            "trust_band": job.trust_band,
        },
        "pack_id": str(pack.pk) if pack else None,
        "fields": results,
        "excluded_sensitive_fields": dropped,
    }


class ExtensionTokenSchema(OpenApiAuthenticationExtension):
    """Tells the OpenAPI schema (and the generated clients) how the extension authenticates."""

    target_class = "apps.answerpacks.extension.ExtensionTokenAuthentication"
    name = "extensionToken"

    def get_security_definition(self, auto_schema):
        return {
            "type": "apiKey",
            "in": "header",
            "name": "Authorization",
            "description": "`Extension <token>`, from POST /api/ai/v1/extension/pair/. Scopes: answerpacks:read, forms:extract.",
        }
