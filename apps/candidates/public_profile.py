"""The candidate's shareable profile: a portfolio page, and a resume in print.

Only *confirmed* facts appear, and of each only the fields a CV would carry
(:data:`FIELDS`): never where a fact was read from, document excerpts or
anything the rules engine keeps for itself. Contact details are hidden unless
the candidate chooses to show them, and the page is off until they turn it on.
"""

from __future__ import annotations

import secrets

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone
from django.utils.text import slugify

from apps.core import audit

from .models import PUBLIC_PROFILE_SECTIONS, Candidate, ProfileFact, PublicProfile

#: Per kind, the fields a public profile shows, in the order a CV lists them.
FIELDS: dict[str, tuple[str, ...]] = {
    "work": ("title", "employer", "city", "country", "start", "end", "current", "duties"),
    "education": ("qualification", "level", "field", "institution", "country", "start", "end", "grade"),
    "certification": ("name", "issuer", "issued", "expires"),
    "test_score": ("test", "overall", "taken", "components"),
    "language": ("language", "level"),
    "skill": ("name",),
}
SECTIONS = tuple(FIELDS)
MAX_DUTIES = 8


def _slug_for(candidate: Candidate) -> str:
    """``ada-obi-4f9a1c``: readable, with a random part so it can't be guessed."""
    user = candidate.user
    name = slugify(f"{user.first_name} {user.last_name}".strip())[:40].strip("-") or "profile"
    return f"{name}-{secrets.token_hex(3)}"


def get_or_create(candidate: Candidate) -> PublicProfile:
    profile = PublicProfile.objects.filter(candidate=candidate).first()
    if profile is not None:
        return profile
    for _ in range(5):
        try:
            with transaction.atomic():
                return PublicProfile.objects.create(candidate=candidate, slug=_slug_for(candidate))
        except IntegrityError:
            # A slug clash (vanishingly rare), or another request made it first.
            existing = PublicProfile.objects.filter(candidate=candidate).first()
            if existing is not None:
                return existing
    raise RuntimeError("Couldn't find a free profile link.")


def url_for(profile: PublicProfile) -> str:
    return f"{settings.FRONTEND_BASE_URL.rstrip('/')}/ai/u/{profile.slug}"


def settings_view(profile: PublicProfile) -> dict:
    """What the candidate's own settings card shows."""
    return {
        "enabled": profile.enabled,
        "slug": profile.slug,
        "url": url_for(profile),
        "headline": profile.headline,
        "suggested_headline": _occupation_title(profile.candidate),
        "about": profile.about,
        "show_email": profile.show_email,
        "show_phone": profile.show_phone,
        "has_verified_phone": bool(profile.candidate.user.phone_verified_at),
        "sections": [section for section in profile.sections if section in FIELDS],
        "view_count": profile.view_count,
        "last_viewed_at": profile.last_viewed_at,
    }


def update(profile: PublicProfile, changes: dict) -> PublicProfile:
    was_enabled = profile.enabled
    for key in ("enabled", "headline", "about", "show_email", "show_phone"):
        if key in changes:
            setattr(profile, key, changes[key])
    if "sections" in changes:
        # Kept in the CV's order, whatever order they were ticked in.
        chosen = set(changes["sections"])
        profile.sections = [section for section in SECTIONS if section in chosen]
    profile.save()
    if profile.enabled != was_enabled:
        audit.record(
            "public_profile_on" if profile.enabled else "public_profile_off",
            target=profile.candidate.user,
            actor=profile.candidate.user,
        )
    return profile


def new_link(profile: PublicProfile) -> PublicProfile:
    """Replace the link: anyone holding the old one sees nothing."""
    for _ in range(5):
        try:
            with transaction.atomic():
                profile.slug = _slug_for(profile.candidate)
                profile.save(update_fields=["slug", "updated_at"])
                break
        except IntegrityError:
            continue
    audit.record("public_profile_new_link", target=profile.candidate.user, actor=profile.candidate.user)
    return profile


def public_view(slug: str) -> dict | None:
    """The page anyone with the link sees, or None when it's off or unknown."""
    profile = PublicProfile.objects.select_related("candidate__user").filter(slug=slug, enabled=True).first()
    if profile is None:
        return None
    PublicProfile.objects.filter(pk=profile.pk).update(
        view_count=F("view_count") + 1, last_viewed_at=timezone.now()
    )
    candidate = profile.candidate
    user = candidate.user
    shown = [section for section in profile.sections if section in FIELDS]
    facts = ProfileFact.objects.filter(
        candidate=candidate, status=ProfileFact.Status.CONFIRMED, kind__in=shown
    ).order_by("created_at")
    sections: dict[str, list[dict]] = {section: [] for section in shown}
    for fact in facts:
        sections[fact.kind].append(_public_fields(fact))
    for kind in ("work", "education"):
        if kind in sections:
            sections[kind].sort(key=_recent_first, reverse=True)
    return {
        "name": user.get_full_name().strip() or user.first_name or "Nasuru member",
        "first_name": user.first_name,
        "headline": profile.headline or _occupation_title(candidate),
        "about": profile.about,
        "email": user.email if profile.show_email and user.email else "",
        "phone": user.phone_e164 if profile.show_phone and user.phone_verified_at else "",
        "sections": sections,
        "updated_at": profile.updated_at,
    }


def _public_fields(fact: ProfileFact) -> dict:
    data = fact.data or {}
    shown = {key: data[key] for key in FIELDS[fact.kind] if data.get(key) not in (None, "", [])}
    if isinstance(shown.get("duties"), list):
        shown["duties"] = [str(duty) for duty in shown["duties"][:MAX_DUTIES]]
    return shown


def _recent_first(entry: dict) -> tuple:
    # Current roles first, then by when they ended (or started), newest first.
    return (bool(entry.get("current")), str(entry.get("end") or ""), str(entry.get("start") or ""))


def _occupation_title(candidate: Candidate) -> str:
    occupation = candidate.occupations.filter(is_primary=True).first()
    return occupation.title if occupation else ""


__all__ = [
    "FIELDS",
    "PUBLIC_PROFILE_SECTIONS",
    "SECTIONS",
    "get_or_create",
    "new_link",
    "public_view",
    "settings_view",
    "update",
    "url_for",
]
