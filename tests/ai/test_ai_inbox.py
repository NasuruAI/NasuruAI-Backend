"""US-504: let my inbox update the board, by suggestion only (M5-6)."""

from urllib.parse import parse_qs, urlsplit

import pytest
from django.core import signing

from apps.candidates import services as candidate_services
from apps.tracking import inbox
from apps.tracking.models import Application, InboxConnection, InboxMessage, State, Suggestion

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"
READONLY = inbox.READONLY_SCOPE


class FakeGoogle:
    """Answers the handful of Google endpoints the inbox uses."""

    def __init__(self, *, scope=f"{READONLY} email", messages=None, refresh_status=200):
        self.scope = scope
        self.messages = messages or {}
        self.refresh_status = refresh_status
        self.calls = []

    def __call__(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        data = kwargs.get("data") or {}
        if url == inbox.TOKEN_URL and data.get("grant_type") == "authorization_code":
            return 200, {"access_token": "at-1", "refresh_token": "rt-1", "scope": self.scope}
        if url == inbox.TOKEN_URL:
            if self.refresh_status != 200:
                return self.refresh_status, {"error": "invalid_grant"}
            return 200, {"access_token": "at-2"}
        if url == inbox.REVOKE_URL:
            return 200, {}
        if url.endswith("/profile"):
            return 200, {"emailAddress": "chidinma@gmail.com"}
        if url.endswith("/messages"):
            return 200, {"messages": [{"id": key} for key in self.messages]}
        message_id = url.rsplit("/", 1)[-1]
        subject, sender, snippet = self.messages[message_id]
        headers = [{"name": "Subject", "value": subject}, {"name": "From", "value": sender}]
        return 200, {"id": message_id, "snippet": snippet, "payload": {"headers": headers}}

    def revoked(self):
        return [kw["data"]["token"] for method, url, kw in self.calls if url == inbox.REVOKE_URL]


@pytest.fixture(autouse=True)
def oauth_client(settings):
    settings.GOOGLE_OAUTH_CLIENT_ID = "client-id"
    settings.GOOGLE_OAUTH_CLIENT_SECRET = "client-secret"  # noqa: S105 - test value


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


@pytest.fixture
def card(candidate):
    return Application.objects.create(
        candidate=candidate,
        kind="job",
        title="Data Analyst",
        organisation="Acme Ltd",
        country="GB",
        state=State.APPLIED,
    )


def _state(ai_client):
    url = ai_client.post(f"{BASE}/me/inbox/connect/").json()["authorization_url"]
    return parse_qs(urlsplit(url).query)["state"][0]


def _connect(ai_client, monkeypatch, fake):
    monkeypatch.setattr(inbox, "google", fake)
    return ai_client.post(
        f"{BASE}/me/inbox/callback/", {"code": "c", "state": _state(ai_client)}, format="json"
    )


# --- Read-only, verified ---------------------------------------------------------------


def test_the_authorization_asks_for_read_only_mail_and_nothing_else(ai_client):
    url = ai_client.post(f"{BASE}/me/inbox/connect/").json()["authorization_url"]
    query = parse_qs(urlsplit(url).query)
    assert set(query["scope"][0].split()) == {READONLY, "email"}
    assert query["access_type"] == ["offline"]


def test_a_read_only_grant_connects_and_the_token_is_encrypted(ai_client, monkeypatch, candidate):
    response = _connect(ai_client, monkeypatch, FakeGoogle())
    assert response.status_code == 201
    assert response.json()["email_address"] == "chidinma@gmail.com"
    assert READONLY in response.json()["scopes"]
    connection = InboxConnection.objects.get(candidate=candidate)
    assert connection.refresh_token == "rt-1"
    from django.db import connection as db

    with db.cursor() as cursor:
        cursor.execute("SELECT refresh_token FROM tracking_inboxconnection")
        stored = cursor.fetchone()[0]
    assert "rt-1" not in stored


@pytest.mark.parametrize(
    "scope, code",
    [
        (f"{READONLY} https://www.googleapis.com/auth/gmail.modify", "scope_too_broad"),
        (f"{READONLY} https://www.googleapis.com/auth/gmail.send", "scope_too_broad"),
        ("https://mail.google.com/", "scope_missing"),
        ("email", "scope_missing"),
    ],
)
def test_any_grant_that_is_not_read_only_is_revoked_and_refused(ai_client, monkeypatch, scope, code):
    fake = FakeGoogle(scope=scope)
    response = _connect(ai_client, monkeypatch, fake)
    assert response.status_code == 400 and response.json()["code"] == code
    assert not InboxConnection.objects.exists()
    assert fake.revoked() == ["rt-1"]


def test_the_state_is_bound_to_the_user_and_expires(ai_client, monkeypatch, django_user_model):
    monkeypatch.setattr(inbox, "google", FakeGoogle())
    forged = signing.dumps({"user": "someone-else"}, salt=inbox.STATE_SALT)
    response = ai_client.post(f"{BASE}/me/inbox/callback/", {"code": "c", "state": forged}, format="json")
    assert response.json()["code"] == "bad_state"
    tampered = ai_client.post(f"{BASE}/me/inbox/callback/", {"code": "c", "state": "junk"}, format="json")
    assert tampered.json()["code"] == "bad_state"


def test_connecting_needs_the_oauth_client(ai_client, settings):
    settings.GOOGLE_OAUTH_CLIENT_ID = ""
    response = ai_client.post(f"{BASE}/me/inbox/connect/")
    assert response.status_code == 503 and response.json()["code"] == "not_configured"


def test_disconnecting_revokes_at_google_and_forgets_the_token(ai_client, monkeypatch):
    fake = FakeGoogle()
    _connect(ai_client, monkeypatch, fake)
    assert ai_client.delete(f"{BASE}/me/inbox/").status_code == 204
    assert not InboxConnection.objects.exists()
    assert fake.revoked() == ["rt-1"]
    assert ai_client.get(f"{BASE}/me/inbox/").status_code == 404


# --- Classify ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "subject, snippet, expected",
    [
        ("Your application to Acme", "Unfortunately we will not be moving forward", State.REJECTED),
        ("Interview invitation — Data Analyst", "We'd like to invite you to an interview", State.INTERVIEW),
        (
            "Next steps",
            "Thank you for interviewing. Unfortunately, we chose other candidates",
            State.REJECTED,
        ),
        ("Offer letter", "We are pleased to offer you the role", State.OFFER),
        ("We received your application", "Thanks for applying to Acme", ""),
        ("Weekly newsletter", "Top 10 tips", ""),
    ],
)
def test_classification(subject, snippet, expected):
    assert inbox.classify(subject, snippet) == expected


# --- Suggestions, never moves -------------------------------------------------------------------


def test_an_interview_email_becomes_a_suggestion_and_the_card_does_not_move(ai_client, monkeypatch, card):
    fake = FakeGoogle(
        messages={
            "m1": (
                "Interview invitation",
                "Acme Recruiting <jobs@acme.com>",
                "We'd like to invite you to an interview",
            )
        }
    )
    _connect(ai_client, monkeypatch, fake)
    assert ai_client.post(f"{BASE}/me/inbox/sync/").json() == {"suggestions": 1}
    card.refresh_from_db()
    assert card.state == State.APPLIED and card.version == 1
    suggestion = Suggestion.objects.get()
    assert suggestion.proposed_state == State.INTERVIEW and suggestion.source == "email"
    assert suggestion.status == Suggestion.Status.PENDING
    assert "Interview invitation" in suggestion.summary


def test_only_ids_and_verdicts_are_kept(ai_client, monkeypatch, card):
    fake = FakeGoogle(
        messages={"m1": ("Offer letter", "Acme <hr@acme.com>", "Pleased to offer, salary £40k")}
    )
    _connect(ai_client, monkeypatch, fake)
    ai_client.post(f"{BASE}/me/inbox/sync/")
    record = InboxMessage.objects.get()
    assert (record.message_id, record.classified_as) == ("m1", State.OFFER)
    assert {f.name for f in InboxMessage._meta.fields} == {
        "id", "connection", "message_id", "classified_as", "suggestion", "seen_at",
    }  # fmt: skip


def test_the_body_is_never_requested(ai_client, monkeypatch, card):
    fake = FakeGoogle(messages={"m1": ("Offer letter", "Acme <hr@acme.com>", "Pleased to offer")})
    _connect(ai_client, monkeypatch, fake)
    ai_client.post(f"{BASE}/me/inbox/sync/")
    formats = [kw["params"]["format"] for _, url, kw in fake.calls if "/messages/" in url]
    assert formats == ["metadata"]


def test_each_message_is_looked_at_once(ai_client, monkeypatch, card):
    fake = FakeGoogle(
        messages={"m1": ("Interview invitation", "Acme <a@acme.com>", "Invite you to an interview")}
    )
    _connect(ai_client, monkeypatch, fake)
    ai_client.post(f"{BASE}/me/inbox/sync/")
    assert ai_client.post(f"{BASE}/me/inbox/sync/").json() == {"suggestions": 0}
    assert Suggestion.objects.count() == 1


def test_an_invalid_move_or_an_unknown_organisation_suggests_nothing(ai_client, monkeypatch, candidate, card):
    Application.objects.create(
        candidate=candidate,
        kind="job",
        title="Analyst",
        organisation="Globex",
        country="GB",
        state=State.SAVED,
    )
    fake = FakeGoogle(
        messages={
            # Globex's card is only saved: saved -> offer is not a valid move.
            "m1": ("Offer letter", "Globex <hr@globex.com>", "Pleased to offer you"),
            # Nobody on the board is called Initech.
            "m2": ("Interview invitation", "Initech <hr@initech.com>", "Invite you to an interview"),
        }
    )
    _connect(ai_client, monkeypatch, fake)
    assert ai_client.post(f"{BASE}/me/inbox/sync/").json() == {"suggestions": 0}
    assert InboxMessage.objects.count() == 2


def test_accepting_a_suggestion_moves_the_card(ai_client, monkeypatch, card):
    fake = FakeGoogle(
        messages={"m1": ("Interview invitation", "Acme <a@acme.com>", "Invite you to an interview")}
    )
    _connect(ai_client, monkeypatch, fake)
    ai_client.post(f"{BASE}/me/inbox/sync/")
    suggestion = Suggestion.objects.get()
    response = ai_client.post(f"{BASE}/me/applications/{card.pk}/suggestions/{suggestion.pk}/accept/")
    assert response.status_code == 200
    card.refresh_from_db()
    assert card.state == State.INTERVIEW


def test_my_move_wins_and_the_email_suggestion_is_outdated(ai_client, monkeypatch, card):
    fake = FakeGoogle(
        messages={"m1": ("Interview invitation", "Acme <a@acme.com>", "Invite you to an interview")}
    )
    _connect(ai_client, monkeypatch, fake)
    ai_client.post(f"{BASE}/me/inbox/sync/")
    moved = ai_client.post(
        f"{BASE}/me/applications/{card.pk}/move/", {"to": State.REJECTED, "version": 1}, format="json"
    )
    assert moved.status_code == 200
    assert Suggestion.objects.get().status == Suggestion.Status.OUTDATED


def test_a_revoked_grant_is_marked_and_stops_nothing_else(ai_client, monkeypatch, card):
    _connect(ai_client, monkeypatch, FakeGoogle())
    monkeypatch.setattr(inbox, "google", FakeGoogle(refresh_status=400))
    assert inbox.sync_all() == {"inboxes": 1, "suggestions": 0}
    assert InboxConnection.objects.get().status == InboxConnection.Status.REVOKED
