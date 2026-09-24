"""Let my inbox update the board, by suggestion only (US-504, M5-6).

1. **Connect.** The candidate authorises Gmail with the ``gmail.readonly``
   scope and nothing else. After the code exchange the scopes Google actually
   granted are checked: a grant without read-only access, or with anything
   broader (``gmail.modify``, ``gmail.send``...), is revoked and refused. The
   ``state`` parameter is signed, bound to the user and expires in ten minutes.
2. **Sync.** Recent messages are read as headers and Google's snippet only
   (``format=metadata``); the body is never fetched. Each message is classified
   once (``InboxMessage`` records its id and verdict, never its content).
3. **Suggest.** A rejection, interview invitation or offer that names the
   organisation on one of the candidate's cards becomes a
   :class:`~apps.tracking.models.Suggestion`, but only when that move is a
   valid transition from the card's current state. The candidate accepts or
   dismisses it; accepting goes through the same version check as a manual
   move, so a card the candidate moved since shows the suggestion as outdated.

Every Google call goes through :func:`google`, the one function tests replace.
"""

from __future__ import annotations

import logging
import re
import secrets
from datetime import timedelta
from urllib.parse import urlencode

import requests
from django.conf import settings
from django.core import signing
from django.db import IntegrityError, transaction
from django.utils import timezone

from . import services
from .models import TRANSITIONS, Application, InboxConnection, InboxMessage, State, Suggestion

logger = logging.getLogger(__name__)

READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
#: Scopes we accept alongside read-only mail: identity only, never mail access.
IDENTITY_SCOPES = {"openid", "email", "https://www.googleapis.com/auth/userinfo.email"}
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a credential
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
STATE_SALT = "tracking.inbox.oauth"
STATE_MAX_AGE = 10 * 60
MAX_MESSAGES_PER_SYNC = 100
TIMEOUT = 15


class InboxError(Exception):
    def __init__(self, message: str, *, code: str):
        super().__init__(message)
        self.code = code


def google(method: str, url: str, **kwargs):
    """The only line that touches Google. Returns ``(status, json_or_None)``."""
    response = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    try:
        return response.status_code, response.json()
    except ValueError:
        return response.status_code, None


def _configured() -> bool:
    return bool(
        getattr(settings, "GOOGLE_OAUTH_CLIENT_ID", "")
        and getattr(settings, "GOOGLE_OAUTH_CLIENT_SECRET", "")
    )


# ---------------------------------------------------------------------------
# Connect and disconnect
# ---------------------------------------------------------------------------


def authorization_url(user) -> str:
    if not _configured():
        raise InboxError("Connecting an inbox isn't available yet.", code="not_configured")
    state = signing.dumps({"user": str(user.pk), "nonce": secrets.token_urlsafe(16)}, salt=STATE_SALT)
    query = {
        "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
        "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
        "response_type": "code",
        "scope": f"{READONLY_SCOPE} email",
        "access_type": "offline",
        "prompt": "consent",
        "include_granted_scopes": "false",
        "state": state,
    }
    return f"{AUTH_URL}?{urlencode(query)}"


def verify_scopes(granted: set[str]) -> None:
    """Read-only mail access, and nothing that could change or send mail."""
    if READONLY_SCOPE not in granted:
        raise InboxError("Google didn't grant read access to your mail.", code="scope_missing")
    extra = granted - IDENTITY_SCOPES - {READONLY_SCOPE}
    if extra:
        raise InboxError(
            "That connection asked for more than read-only access, so we didn't keep it.",
            code="scope_too_broad",
        )


def connect(candidate, *, code: str, state: str) -> InboxConnection:
    try:
        payload = signing.loads(state, salt=STATE_SALT, max_age=STATE_MAX_AGE)
    except signing.BadSignature as exc:
        raise InboxError("That link has expired. Start connecting again.", code="bad_state") from exc
    if payload.get("user") != str(candidate.user_id):
        raise InboxError("That link was started by a different account.", code="bad_state")

    status, token = google(
        "POST",
        TOKEN_URL,
        data={
            "code": code,
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            "redirect_uri": settings.GOOGLE_OAUTH_REDIRECT_URI,
            "grant_type": "authorization_code",
        },
    )
    if status != 200 or not token or not token.get("refresh_token"):
        raise InboxError("Google didn't complete the connection. Try again.", code="exchange_failed")
    granted = set((token.get("scope") or "").split())
    try:
        verify_scopes(granted)
    except InboxError:
        _revoke(token["refresh_token"])
        raise

    status, profile = google(
        "GET", f"{GMAIL}/profile", headers={"Authorization": f"Bearer {token['access_token']}"}
    )
    email = (profile or {}).get("emailAddress", "") if status == 200 else ""
    with transaction.atomic():
        previous = InboxConnection.objects.filter(candidate=candidate).first()
        if previous is not None:
            _revoke(previous.refresh_token)
            previous.delete()
        return InboxConnection.objects.create(
            candidate=candidate,
            email_address=email,
            refresh_token=token["refresh_token"],
            scopes=sorted(granted),
        )


def disconnect(candidate) -> bool:
    connection = InboxConnection.objects.filter(candidate=candidate).first()
    if connection is None:
        return False
    _revoke(connection.refresh_token)
    connection.delete()
    return True


def _revoke(refresh_token: str) -> None:
    try:
        google("POST", REVOKE_URL, data={"token": refresh_token})
    except requests.RequestException:
        # Deleting our copy is what matters; the grant also lapses unused.
        logger.warning("Could not reach Google to revoke an inbox grant.")


# ---------------------------------------------------------------------------
# Classify and match
# ---------------------------------------------------------------------------

#: Checked in this order: a rejection often mentions the interview it follows.
_PATTERNS: list[tuple[str, re.Pattern]] = [
    (
        State.REJECTED,
        re.compile(
            r"unfortunately|regret to inform|not (?:be )?(?:moving|proceeding) forward|decided not to proceed"
            r"|other candidates|not been successful|unsuccessful|position has been filled",
            re.I,
        ),
    ),
    (
        State.OFFER,
        re.compile(
            r"pleased to offer|offer of employment|offer letter|job offer|we(?:'d| would) like to offer", re.I
        ),
    ),
    (
        State.INTERVIEW,
        re.compile(
            r"invit\w* (?:you )?(?:to|for) (?:an? )?(?:interview|call|chat|assessment)|schedule (?:an? )?(?:interview|call)"
            r"|interview invitation|next stage|book a time",
            re.I,
        ),
    ),
]
_ORG_NOISE = re.compile(r"\b(ltd|limited|plc|inc|llc|gmbh|ag|co|corp|group|holdings|uk|the)\b\.?", re.I)


def classify(subject: str, snippet: str) -> str:
    text = f"{subject}\n{snippet}"
    for state, pattern in _PATTERNS:
        if pattern.search(text):
            return state
    return ""


def _org_key(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", _ORG_NOISE.sub(" ", name.lower())).strip()


def match(candidate, *, sender: str, subject: str, proposed: str) -> Application | None:
    """The card this email is about: its organisation named by the sender or
    subject, and ``proposed`` a valid move from where the card is now."""
    haystack = f" {re.sub(r'[^a-z0-9]+', ' ', f'{sender} {subject}'.lower())} "
    for app in Application.objects.filter(candidate=candidate, archived=False):
        key = _org_key(app.organisation)
        if key and f" {key} " in haystack and proposed in TRANSITIONS.get(app.state, set()):
            return app
    return None


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def _access_token(connection: InboxConnection) -> str:
    status, token = google(
        "POST",
        TOKEN_URL,
        data={
            "refresh_token": connection.refresh_token,
            "client_id": settings.GOOGLE_OAUTH_CLIENT_ID,
            "client_secret": settings.GOOGLE_OAUTH_CLIENT_SECRET,
            "grant_type": "refresh_token",
        },
    )
    if status == 400 and (token or {}).get("error") == "invalid_grant":
        raise InboxError("Access was withdrawn at Google.", code="revoked")
    if status != 200 or not token:
        raise InboxError(f"Google token refresh failed (HTTP {status}).", code="refresh_failed")
    return token["access_token"]


def _header(message: dict, name: str) -> str:
    for header in (message.get("payload") or {}).get("headers", []):
        if header.get("name", "").lower() == name.lower():
            return header.get("value", "")
    return ""


def sync(connection: InboxConnection) -> int:
    """Look at new messages once each; returns the suggestions made."""
    try:
        access = _access_token(connection)
    except InboxError as error:
        status = InboxConnection.Status.REVOKED if error.code == "revoked" else InboxConnection.Status.ERROR
        InboxConnection.objects.filter(pk=connection.pk).update(status=status, last_error=str(error)[:300])
        return 0
    auth = {"Authorization": f"Bearer {access}"}
    lookback = connection.last_synced_at or timezone.now() - timedelta(
        days=getattr(settings, "INBOX_FIRST_SYNC_DAYS", 14)
    )
    after = int((lookback - timedelta(hours=1)).timestamp())  # overlap: the ledger drops repeats
    status, listing = google(
        "GET",
        f"{GMAIL}/messages",
        headers=auth,
        params={"q": f"after:{after}", "maxResults": MAX_MESSAGES_PER_SYNC},
    )
    if status != 200:
        InboxConnection.objects.filter(pk=connection.pk).update(
            status=InboxConnection.Status.ERROR, last_error=f"Listing failed (HTTP {status})"
        )
        return 0

    seen = set(connection.messages.values_list("message_id", flat=True))
    made = 0
    for item in (listing or {}).get("messages", []):
        message_id = item.get("id", "")
        if not message_id or message_id in seen:
            continue
        status, message = google(
            "GET",
            f"{GMAIL}/messages/{message_id}",
            headers=auth,
            params={"format": "metadata", "metadataHeaders": ["Subject", "From"]},
        )
        if status != 200 or not message:
            continue
        made += _consider(connection, message_id, message)
    InboxConnection.objects.filter(pk=connection.pk).update(
        last_synced_at=timezone.now(), status=InboxConnection.Status.ACTIVE, last_error=""
    )
    return made


def _consider(connection: InboxConnection, message_id: str, message: dict) -> int:
    subject, sender = _header(message, "Subject"), _header(message, "From")
    proposed = classify(subject, message.get("snippet", ""))
    app = match(connection.candidate, sender=sender, subject=subject, proposed=proposed) if proposed else None
    try:
        with transaction.atomic():
            record = InboxMessage.objects.create(
                connection=connection, message_id=message_id, classified_as=proposed
            )
            if app is None:
                return 0
            already = Suggestion.objects.filter(
                application=app, proposed_state=proposed, status=Suggestion.Status.PENDING
            ).exists()
            if already:
                return 0
            label = State(proposed).label.lower()
            suggestion = services.suggest(
                app,
                proposed,
                source="email",
                summary=f"Email from {sender[:120]}: “{subject[:200]}” looks like {label}.",
            )
            record.suggestion = suggestion
            record.save(update_fields=["suggestion"])
    except IntegrityError:
        return 0  # another sync looked at this message first
    return 1


def sync_all() -> dict:
    """Beat, hourly: every connected inbox."""
    done = made = 0
    for connection in InboxConnection.objects.filter(
        status__in=[InboxConnection.Status.ACTIVE, InboxConnection.Status.ERROR]
    ).select_related("candidate"):
        try:
            made += sync(connection)
            done += 1
        except Exception:  # noqa: BLE001 - one inbox's failure must not stop the rest
            logger.exception("Inbox sync failed for connection %s", connection.pk)
    return {"inboxes": done, "suggestions": made}
