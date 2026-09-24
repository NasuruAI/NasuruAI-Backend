"""Settings a deployed environment must not start with.

`check --deploy` reports most of these, but only when someone runs it. This
runs on every start: a staging or production process with a missing key or
DEBUG on stops with the full list of problems, instead of running insecurely
until someone notices.
"""

from __future__ import annotations

DEPLOYED = ("staging", "production")
DEFAULT_SECRET_KEY = "dev-only-insecure-key-change-me"  # noqa: S105 - the known-bad value we refuse


def insecure_settings(s: dict) -> list[str]:
    """Every reason these settings are unsafe to deploy; empty when they are fine."""
    problems = []
    secret = s.get("SECRET_KEY") or ""
    if secret == DEFAULT_SECRET_KEY or secret.startswith("django-insecure") or len(secret) < 50:
        problems.append("DJANGO_SECRET_KEY must be set to a random value of at least 50 characters.")
    if s.get("DEBUG"):
        problems.append("DJANGO_DEBUG must be False.")
    if "*" in (s.get("ALLOWED_HOSTS") or []):
        problems.append("DJANGO_ALLOWED_HOSTS must list the real hosts, not '*'.")
    if not s.get("FIELD_ENCRYPTION_KEY"):
        problems.append("FIELD_ENCRYPTION_KEY must be set: gateway credentials are encrypted with it.")
    if not s.get("VAULT_MASTER_KEY"):
        problems.append("VAULT_MASTER_KEY must be set: candidate documents are encrypted with it.")
    if s.get("VAULT_ALLOW_DERIVED_KEY"):
        problems.append("VAULT_ALLOW_DERIVED_KEY must be False: derived keys are for development only.")
    return problems
