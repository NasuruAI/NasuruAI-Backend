"""The SSRF guard: staff-entered URLs never reach our own network."""

import socket
from unittest import mock

import pytest

from apps.core import netguard
from apps.core.netguard import UnsafeURL

PUBLIC = "93.184.216.34"


def _resolve(mapping):
    def getaddrinfo(host, *args, **kwargs):
        if host not in mapping:
            raise socket.gaierror("unknown host")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in mapping[host]]

    return mock.patch("apps.core.netguard.socket.getaddrinfo", getaddrinfo)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.5",
        "172.16.3.4",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "100.64.0.1",
        "::1",
        "fd00::1",
    ],
)
def test_private_loopback_and_metadata_addresses_are_refused(address):
    with _resolve({"inside.example": [address]}), pytest.raises(UnsafeURL, match="non-public"):
        netguard.check_url("https://inside.example/page")


def test_one_private_address_among_public_ones_is_enough_to_refuse():
    with _resolve({"mixed.example": [PUBLIC, "10.0.0.1"]}), pytest.raises(UnsafeURL):
        netguard.check_url("https://mixed.example/")


def test_a_public_host_is_allowed():
    with _resolve({"www.gov.uk": [PUBLIC]}):
        netguard.check_url("https://www.gov.uk/skilled-worker-visa")


@pytest.mark.parametrize(
    "url, reason",
    [
        ("file:///etc/passwd", "Only http and https"),
        ("gopher://www.gov.uk/", "Only http and https"),
        ("https://user:pass@www.gov.uk/", "credentials"),
        ("https://www.gov.uk:6379/", "Port 6379"),
        ("https:///nohost", "no host"),
    ],
)
def test_schemes_credentials_and_ports_are_refused(url, reason):
    with _resolve({"www.gov.uk": [PUBLIC]}), pytest.raises(UnsafeURL, match=reason):
        netguard.check_url(url)


def test_a_host_that_does_not_resolve_is_refused():
    with _resolve({}), pytest.raises(UnsafeURL, match="does not resolve"):
        netguard.check_url("https://nowhere.invalid/")


class _Response:
    def __init__(self, status=200, headers=None, body=b"ok"):
        self.status_code = status
        self.headers = headers or {}
        self._body = body
        self.encoding = "utf-8"

    @property
    def is_redirect(self):
        return self.status_code in (301, 302, 303, 307, 308)

    def iter_content(self, size):
        for start in range(0, len(self._body), size):
            yield self._body[start : start + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_a_redirect_to_the_metadata_endpoint_is_refused():
    hops = iter([_Response(302, {"location": "http://169.254.169.254/latest/meta-data/"})])
    with (
        _resolve({"www.gov.uk": [PUBLIC], "169.254.169.254": ["169.254.169.254"]}),
        mock.patch("requests.get", lambda *a, **k: next(hops)),
        pytest.raises(UnsafeURL, match="non-public"),
    ):
        netguard.get("https://www.gov.uk/moved", headers={}, timeout=5)


def test_public_redirects_are_followed_and_reported():
    hops = iter(
        [_Response(301, {"location": "/new"}), _Response(200, {"Content-Type": "text/html"}, b"<p>hi</p>")]
    )
    with _resolve({"www.gov.uk": [PUBLIC]}), mock.patch("requests.get", lambda *a, **k: next(hops)):
        status, headers, text, final = netguard.get("https://www.gov.uk/old", headers={}, timeout=5)
    assert (status, text, final) == (200, "<p>hi</p>", "https://www.gov.uk/new")
    assert headers["content-type"] == "text/html"


def test_redirect_loops_stop():
    with (
        _resolve({"www.gov.uk": [PUBLIC]}),
        mock.patch("requests.get", lambda *a, **k: _Response(302, {"location": "/again"})),
        pytest.raises(UnsafeURL, match="redirects"),
    ):
        netguard.get("https://www.gov.uk/", headers={}, timeout=5)


def test_an_oversized_body_is_refused():
    with (
        _resolve({"www.gov.uk": [PUBLIC]}),
        mock.patch("requests.get", lambda *a, **k: _Response(200, {}, b"x" * 2048)),
        pytest.raises(UnsafeURL, match="larger than"),
    ):
        netguard.get("https://www.gov.uk/", headers={}, timeout=5, max_bytes=1024)


def test_the_source_fetcher_treats_an_unsafe_url_as_blocked_not_retryable(settings):
    from apps.sources import fetch

    settings.SOURCES_RATE_LIMIT_ENABLED = False
    with (
        mock.patch.object(fetch, "robots_allows", return_value=True),
        mock.patch("apps.core.netguard.check_url", side_effect=UnsafeURL("non-public")),
        pytest.raises(fetch.FetchBlocked, match="non-public"),
    ):
        fetch.fetch("https://inside.example/")
