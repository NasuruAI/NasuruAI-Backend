"""Outbound requests to URLs a person typed in, without reaching our own network.

A research source URL is entered by staff and fetched by the server. Without
a guard, a typo, a malicious insider, or a redirect from a compromised site can
point that fetch at the cloud metadata endpoint (169.254.169.254), at Redis or
Postgres on the private network, or at localhost, and the response is stored
and shown back. This module:

* allows http and https only, on the default ports;
* resolves the host and refuses unless *every* address is public;
* follows redirects itself, re-checking each hop, up to a limit;
* stops reading once the body passes a size cap.

Calls to fixed third-party APIs (Greenhouse, Paystack, ...) do not need this:
their host is a constant. See docs/security.md.
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urljoin, urlsplit

MAX_REDIRECTS = 5
MAX_BYTES = 5 * 1024 * 1024
ALLOWED_PORTS = {"http": 80, "https": 443}


class UnsafeURL(ValueError):
    """The URL points somewhere the server must not fetch."""


def _addresses(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror as exc:
        raise UnsafeURL(f"{host} does not resolve") from exc
    return [ipaddress.ip_address(str(info[4][0]).split("%", 1)[0]) for info in infos]


def check_url(url: str) -> None:
    """Raise :class:`UnsafeURL` unless ``url`` is http(s) to public addresses only."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_PORTS:
        raise UnsafeURL(f"Only http and https URLs can be fetched, not {scheme or 'no scheme'}")
    if parts.username or parts.password:
        raise UnsafeURL("URLs with credentials in them are not fetched")
    host = parts.hostname
    if not host:
        raise UnsafeURL("The URL has no host")
    try:
        port = parts.port
    except ValueError as exc:
        raise UnsafeURL("The URL has an invalid port") from exc
    if port not in (None, ALLOWED_PORTS[scheme]):
        raise UnsafeURL(f"Port {port} is not fetched; only the standard {scheme} port is")
    addresses = _addresses(host)
    blocked = [str(a) for a in addresses if not a.is_global]
    if not addresses or blocked:
        raise UnsafeURL(f"{host} resolves to a non-public address ({', '.join(blocked) or 'none'})")


def get(url: str, *, headers: dict, timeout: float, max_bytes: int = MAX_BYTES):
    """GET ``url`` with every hop checked. Returns ``(status, headers, text, final_url)``."""
    import requests

    current = url
    for _ in range(MAX_REDIRECTS + 1):
        check_url(current)
        with requests.get(
            current, headers=headers, timeout=timeout, allow_redirects=False, stream=True
        ) as response:
            if response.is_redirect and response.headers.get("location"):
                current = urljoin(current, response.headers["location"])
                continue
            body = bytearray()
            for chunk in response.iter_content(64 * 1024):
                body.extend(chunk)
                if len(body) > max_bytes:
                    raise UnsafeURL(f"The response is larger than {max_bytes // (1024 * 1024)} MB")
            encoding = response.encoding or "utf-8"
            return (
                response.status_code,
                {k.lower(): v for k, v in response.headers.items()},
                bytes(body).decode(encoding, errors="replace"),
                current,
            )
    raise UnsafeURL(f"More than {MAX_REDIRECTS} redirects")
