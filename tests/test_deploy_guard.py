"""A deployed process with insecure settings refuses to start."""

import base64
import os
import subprocess
import sys
from pathlib import Path

import pytest

from config.guards import DEFAULT_SECRET_KEY, insecure_settings

BACKEND = Path(__file__).resolve().parent.parent

SAFE = {
    "SECRET_KEY": "k" * 64,
    "DEBUG": False,
    "ALLOWED_HOSTS": ["api.nasuru.example"],
    "FIELD_ENCRYPTION_KEY": "fernet-key",
    "VAULT_MASTER_KEY": "vault-key",
    "VAULT_ALLOW_DERIVED_KEY": False,
}


def test_safe_settings_pass():
    assert insecure_settings(SAFE) == []


@pytest.mark.parametrize(
    "override, message",
    [
        ({"SECRET_KEY": DEFAULT_SECRET_KEY}, "DJANGO_SECRET_KEY"),
        ({"SECRET_KEY": "django-insecure-" + "x" * 50}, "DJANGO_SECRET_KEY"),
        ({"SECRET_KEY": "short"}, "DJANGO_SECRET_KEY"),
        ({"DEBUG": True}, "DJANGO_DEBUG"),
        ({"ALLOWED_HOSTS": ["*"]}, "DJANGO_ALLOWED_HOSTS"),
        ({"FIELD_ENCRYPTION_KEY": ""}, "FIELD_ENCRYPTION_KEY"),
        ({"VAULT_MASTER_KEY": ""}, "VAULT_MASTER_KEY"),
        ({"VAULT_ALLOW_DERIVED_KEY": True}, "VAULT_ALLOW_DERIVED_KEY"),
    ],
)
def test_each_insecure_setting_is_reported(override, message):
    problems = insecure_settings(SAFE | override)
    assert len(problems) == 1
    assert message in problems[0]


def _load_settings(**env):
    """Import the real settings in a fresh interpreter with ``env`` on top."""
    return subprocess.run(  # noqa: S603 - fixed argv, our own interpreter
        [sys.executable, "-c", "import config.settings"],
        cwd=BACKEND,
        env=os.environ | env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_production_without_keys_does_not_start():
    result = _load_settings(
        ENVIRONMENT="production",
        DJANGO_DEBUG="False",
        PAYMENTS_MOCK_MODE="False",
        DJANGO_SECRET_KEY=DEFAULT_SECRET_KEY,
        FIELD_ENCRYPTION_KEY="",
        VAULT_MASTER_KEY="",
    )
    assert result.returncode != 0
    assert "Refusing to start with ENVIRONMENT=production" in result.stderr
    for name in ("DJANGO_SECRET_KEY", "FIELD_ENCRYPTION_KEY", "VAULT_MASTER_KEY"):
        assert name in result.stderr


def test_production_with_keys_starts():
    # A dummy 32-byte key, built here rather than written as a literal that
    # secret scanners would (rightly) flag.
    dummy_key = base64.b64encode(b"ABCDEFGHIJKLMNOPQRSTUVWXYZ012345").decode()
    result = _load_settings(
        ENVIRONMENT="production",
        DJANGO_DEBUG="False",
        PAYMENTS_MOCK_MODE="False",
        DJANGO_SECRET_KEY="s" * 64,
        FIELD_ENCRYPTION_KEY=dummy_key,
        VAULT_MASTER_KEY=dummy_key,
    )
    assert result.returncode == 0, result.stderr


def test_the_admin_path_is_configurable(settings):
    from django.urls import clear_url_caches, resolve

    assert settings.ADMIN_URL == "admin/"
    clear_url_caches()
    assert resolve("/admin/").app_name == "admin"
