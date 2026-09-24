"""Push through Firebase Cloud Messaging (HTTP v1).

The service account signs a short JWT (RS256, with the ``cryptography``
package already in the stack), exchanges it for an access token, and each
device gets one ``messages:send`` call. A token FCM reports as unregistered
switches that device off; it is never retried.

Configured by ``FCM_PROJECT_ID`` and ``FCM_SERVICE_ACCOUNT_JSON`` (the key file's
contents). Without them push is "not configured" and simply isn't offered.
"""

from __future__ import annotations

import base64
import json
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from django.conf import settings

from apps.notifications.providers import ChannelNotConfigured

TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a credential
SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"

_lock = threading.Lock()
_cached: dict = {"token": None, "expires": 0.0}


class TransientPushError(RuntimeError):
    """Worth retrying: FCM or Google auth is having a bad moment."""


def is_configured() -> bool:
    return bool(getattr(settings, "FCM_PROJECT_ID", "")) and bool(
        getattr(settings, "FCM_SERVICE_ACCOUNT_JSON", "")
    )


def http_post(url: str, *, data=None, json_body=None, headers=None, timeout: float = 10):
    """The only line that touches the network. Tests replace this function.
    Returns ``(status_code, parsed_json_or_None)``."""
    import requests

    response = requests.post(url, data=data, json=json_body, headers=headers or {}, timeout=timeout)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _assertion(account: dict) -> str:
    now = int(time.time())
    header = {"alg": "RS256", "typ": "JWT"}
    claims = {"iss": account["client_email"], "scope": SCOPE, "aud": TOKEN_URL, "iat": now, "exp": now + 3600}
    signing_input = f"{_b64(json.dumps(header).encode())}.{_b64(json.dumps(claims).encode())}".encode()
    key = serialization.load_pem_private_key(account["private_key"].encode(), password=None)
    if not isinstance(key, rsa.RSAPrivateKey):
        # RS256 needs an RSA key; Google service-account keys always are. Anything
        # else is a misconfiguration, reported as one rather than a crash in sign().
        raise ChannelNotConfigured("FCM_SERVICE_ACCOUNT_JSON does not hold an RSA private key.")
    signature = key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input.decode()}.{_b64(signature)}"


def _access_token() -> str:
    with _lock:
        if _cached["token"] and _cached["expires"] > time.time() + 60:
            return _cached["token"]
        account = json.loads(settings.FCM_SERVICE_ACCOUNT_JSON)
        status, body = http_post(
            TOKEN_URL,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": _assertion(account),
            },
        )
        if status != 200 or not body or "access_token" not in body:
            raise TransientPushError(f"Google auth answered {status}.")
        _cached.update(token=body["access_token"], expires=time.time() + int(body.get("expires_in", 3600)))
        return _cached["token"]


def send(delivery, devices) -> str:
    """Send to every enabled device. Returns the first message name FCM gave.
    Raises ``ChannelNotConfigured`` when nothing can be sent at all."""
    if not is_configured():
        raise ChannelNotConfigured("Push isn't configured.")
    devices = [device for device in devices if device.enabled]
    if not devices:
        raise ChannelNotConfigured("No device registered for push.")
    token = _access_token()
    url = SEND_URL.format(project=settings.FCM_PROJECT_ID)
    names, transient = [], None
    for device in devices:
        message = {
            "message": {
                "token": device.token,
                "notification": {"title": delivery.subject or "Nasuru AI", "body": delivery.body[:500]},
                "data": {
                    "delivery_id": str(delivery.pk),
                    "category": delivery.category,
                    "action_url": delivery.action_url,
                },
            }
        }
        status, body = http_post(url, json_body=message, headers={"Authorization": f"Bearer {token}"})
        if status == 200 and body:
            names.append(body.get("name", ""))
        elif status == 401:
            _cached.update(
                token=None, expires=0.0
            )  # our access token, not the device: fetch a new one next time
            transient = TransientPushError("FCM refused our access token.")
        elif status == 429 or status >= 500:
            transient = TransientPushError(f"FCM answered {status}.")
        else:
            # 404 UNREGISTERED, 400 INVALID_ARGUMENT, 403 SENDER_ID_MISMATCH: the
            # token will never work again. Switch the device off.
            device.enabled = False
            device.save(update_fields=["enabled", "updated_at"])
    if names:
        return names[0]
    if transient is not None:
        raise transient
    raise ChannelNotConfigured("Every registered device was rejected by FCM.")
