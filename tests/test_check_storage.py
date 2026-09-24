"""`manage.py check_storage` must exit non-zero on failure, so a deploy can gate on it."""

from io import StringIO
from unittest import mock

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

S3 = "storages.backends.s3.S3Storage"


def _r2(**options):
    base = {
        "bucket_name": "nasuru-docs",
        "endpoint_url": "https://acct.r2.cloudflarestorage.com",
        "access_key": "key",
        "secret_key": "secret",
    }
    return {"default": {"BACKEND": S3, "OPTIONS": base | options}}


def _run() -> str:
    out = StringIO()
    call_command("check_storage", stdout=out)
    return out.getvalue()


def test_local_disk_is_reported_and_passes():
    assert "local disk" in _run()


def test_an_endpoint_that_includes_the_bucket_fails(settings):
    settings.STORAGES = _r2(endpoint_url="https://acct.r2.cloudflarestorage.com/nasuru-docs")
    with pytest.raises(CommandError, match="misconfigured"):
        _run()


def test_missing_credentials_fail(settings):
    settings.STORAGES = _r2(access_key="")
    with pytest.raises(CommandError, match="misconfigured"):
        _run()


def _fake_storage(url="https://acct.r2.cloudflarestorage.com/x?X-Amz-Signature=abc", fail_on=None):
    storage = mock.MagicMock()
    storage.save.return_value = "probe/key.txt"
    storage.open.return_value.__enter__.return_value.read.return_value = b"nasuru storage check"
    storage.url.return_value = url
    if fail_on:
        getattr(storage, fail_on).side_effect = PermissionError("denied")
    return storage


def test_a_full_round_trip_passes(settings):
    settings.STORAGES = _r2()
    with mock.patch("apps.core.management.commands.check_storage.default_storage", _fake_storage()):
        assert "Storage is working." in _run()


@pytest.mark.parametrize("step, method", [("write", "save"), ("read", "open"), ("delete", "delete")])
def test_a_failed_step_fails_the_command(settings, step, method):
    settings.STORAGES = _r2()
    with (
        mock.patch(
            "apps.core.management.commands.check_storage.default_storage", _fake_storage(fail_on=method)
        ),
        pytest.raises(CommandError, match=f"Storage {step} failed"),
    ):
        _run()


def test_an_unsigned_url_fails_because_documents_would_be_public(settings):
    settings.STORAGES = _r2()
    unsigned = _fake_storage(url="https://pub.example.com/probe/key.txt")
    with (
        mock.patch("apps.core.management.commands.check_storage.default_storage", unsigned),
        pytest.raises(CommandError, match="not signed"),
    ):
        _run()
