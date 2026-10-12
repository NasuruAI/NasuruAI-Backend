"""apps.notify — the delivery ledger: once per channel, send-time policy,
retries, the sweeper, rescheduling, push, and settings."""

import json
from datetime import time, timedelta

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.core import mail
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import StudentProfile
from apps.notifications import providers as agency_providers
from apps.notifications.models import Notification
from apps.notify import push, services
from apps.notify.models import Delivery, Device
from apps.taskq import api as taskq

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def user(ai_user):
    StudentProfile.objects.get_or_create(user=ai_user)
    return ai_user


def schedule(user, key="deadline:1:2027-06-30:d30", **extra):
    fields = {
        "category": "deadline",
        "subject": "Deadline in 30 days",
        "body": "Your application closes on 30 June.",
    }
    return services.schedule(user, key=key, **{**fields, **extra})


def send_all():
    for delivery in Delivery.objects.filter(state="queued", not_before__lte=timezone.now()):
        services.send(delivery.pk)


def state(channel="email"):
    return Delivery.objects.get(channel=channel).state


# --- Scheduling -------------------------------------------------------------------------------


def test_scheduling_twice_is_one_row_per_channel(user):
    assert schedule(user) == ["in_app", "email"]  # no push device, no WhatsApp opt-in
    schedule(user)
    assert Delivery.objects.count() == 2


def test_in_app_is_always_there_and_email_follows_preferences(user):
    services.set_preference(user, "deadline", "email", False)
    assert schedule(user) == ["in_app"]


def test_sending_delivers_once_and_records_the_inbox(user):
    schedule(user)
    send_all()
    send_all()
    assert len(mail.outbox) == 1 and mail.outbox[0].subject == "Deadline in 30 days"
    assert set(Delivery.objects.values_list("state", flat=True)) == {"sent"}
    inbox = Notification.objects.filter(recipient=user)
    assert inbox.filter(channel="in_app", status="sent").count() == 1
    assert inbox.filter(channel="email", status="sent").count() == 1


def test_the_durable_queue_sends_what_is_due(user):
    schedule(user)
    schedule(user, key="later", send_at=timezone.now() + timedelta(days=1))
    assert services.dispatch_due() == 2
    taskq.drain()
    assert len(mail.outbox) == 1
    assert Delivery.objects.filter(dedupe_key="later", state="queued").count() == 2


# --- Send-time policy -------------------------------------------------------------------------


def test_quiet_hours_hold_messages_until_they_end(user):
    now = timezone.localtime()
    StudentProfile.objects.filter(user=user).update(
        quiet_hours_start=(now - timedelta(hours=1)).time(), quiet_hours_end=(now + timedelta(hours=2)).time()
    )
    schedule(user)
    send_all()
    email = Delivery.objects.get(channel="email")
    assert email.state == "queued" and email.not_before > timezone.now() + timedelta(hours=1)
    assert state("in_app") == "sent"  # the inbox record isn't a buzz
    assert mail.outbox == []


def test_urgent_messages_ignore_quiet_hours(user):
    StudentProfile.objects.filter(user=user).update(
        quiet_hours_start=time(0, 0), quiet_hours_end=time(23, 59)
    )
    schedule(user, urgent=True)
    send_all()
    assert len(mail.outbox) == 1


def test_the_daily_cap_moves_extra_messages_to_tomorrow(user, settings):
    settings.NOTIFY_DAILY_CAP = 1
    schedule(user, key="a")
    schedule(user, key="b")
    send_all()
    assert len(mail.outbox) == 1
    waiting = Delivery.objects.get(channel="email", state="queued")
    assert timezone.localtime(waiting.not_before).hour == 8


def test_switching_a_channel_off_after_scheduling_stops_it(user):
    schedule(user)
    services.set_preference(user, "deadline", "email", False)
    send_all()
    assert state() == "suppressed" and mail.outbox == []


# --- Failures, the sweeper, rescheduling -----------------------------------------------------


def test_transient_failures_back_off_then_give_up(user, monkeypatch):
    monkeypatch.setattr(
        agency_providers, "send", lambda notification: (_ for _ in ()).throw(RuntimeError("SMTP down"))
    )
    schedule(user)
    services.send(Delivery.objects.get(channel="email").pk)
    email = Delivery.objects.get(channel="email")
    assert email.state == "queued" and email.not_before > timezone.now() and "SMTP down" in email.error
    for _ in range(services.MAX_ATTEMPTS):
        Delivery.objects.filter(pk=email.pk).update(not_before=timezone.now())
        services.send(email.pk)
    assert state() == "failed"


def test_a_channel_that_cant_work_fails_at_once(user, monkeypatch):
    def unreachable(notification):
        raise agency_providers.ChannelNotConfigured("no address")

    monkeypatch.setattr(agency_providers, "send", unreachable)
    schedule(user)
    send_all()
    assert state() == "failed"


def test_the_sweeper_resends_a_stuck_row_once_and_only_once(user):
    schedule(user)
    stale = timezone.now() - timedelta(minutes=10)
    Delivery.objects.filter(channel="email").update(state="sending", sending_since=stale)
    assert services.sweep() == {"resent": 1, "failed": 0}
    email = Delivery.objects.get(channel="email")
    assert (email.state, email.uncertain_resend) == ("queued", True)
    Delivery.objects.filter(pk=email.pk).update(state="sending", sending_since=stale)
    assert services.sweep() == {"resent": 0, "failed": 1}


def test_a_moved_deadline_suppresses_unsent_reminders_and_never_repeats_sent_ones(user):
    schedule(user, key="deadline:1:2027-06-30:d60")
    send_all()
    schedule(user, key="deadline:1:2027-06-30:d30", send_at=timezone.now() + timedelta(days=30))
    assert services.suppress("deadline:1:2027-06-30:") == 2
    assert set(Delivery.objects.filter(dedupe_key__endswith="d60").values_list("state", flat=True)) == {
        "sent"
    }
    assert set(Delivery.objects.filter(dedupe_key__endswith="d30").values_list("state", flat=True)) == {
        "suppressed"
    }


# --- Push -------------------------------------------------------------------------------------


@pytest.fixture
def fcm(settings, monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
    )
    settings.FCM_PROJECT_ID = "nasuru-test"
    settings.FCM_SERVICE_ACCOUNT_JSON = json.dumps(
        {"client_email": "push@nasuru-test.iam.gserviceaccount.com", "private_key": pem.decode()}
    )
    push._cached.update(token=None, expires=0.0)
    answers = {"send": (200, {"name": "projects/nasuru-test/messages/1"})}
    calls = []

    def post(url, *, data=None, json_body=None, headers=None, timeout=10):
        calls.append((url, data, json_body, headers))
        if url == push.TOKEN_URL:
            assert data["assertion"].count(".") == 2  # a signed JWT
            return 200, {"access_token": "ya29.test", "expires_in": 3600}
        return answers["send"]

    monkeypatch.setattr(push, "http_post", post)
    return {"answers": answers, "calls": calls}


def test_push_goes_to_every_registered_device(user, fcm):
    services.register_device(user, token="tok-1", platform="android")
    assert schedule(user)[:2] == ["in_app", "push"]
    send_all()
    delivery = Delivery.objects.get(channel="push")
    assert (delivery.state, delivery.provider_message_id) == ("sent", "projects/nasuru-test/messages/1")
    message = fcm["calls"][-1][2]["message"]
    assert message["token"] == "tok-1" and message["notification"]["title"] == "Deadline in 30 days"
    assert fcm["calls"][-1][3]["Authorization"] == "Bearer ya29.test"


def test_a_dead_token_switches_its_device_off(user, fcm):
    services.register_device(user, token="tok-dead", platform="ios")
    fcm["answers"]["send"] = (
        404,
        {"error": {"status": "NOT_FOUND", "details": [{"errorCode": "UNREGISTERED"}]}},
    )
    schedule(user)
    send_all()
    assert state("push") == "failed" and not Device.objects.get().enabled
    assert "push" not in schedule(user, key="next")  # not offered again until the app re-registers


def test_push_outages_retry(user, fcm):
    services.register_device(user, token="tok-1", platform="android")
    fcm["answers"]["send"] = (503, None)
    schedule(user)
    send_all()
    assert state("push") == "queued" and Device.objects.get().enabled


def test_push_is_not_offered_until_configured(user, settings):
    settings.FCM_PROJECT_ID = ""
    services.register_device(user, token="tok-1", platform="android")
    assert "push" not in schedule(user)


# --- Settings API -----------------------------------------------------------------------------


def test_preferences_can_be_read_and_changed_within_the_rules(ai_client, user):
    data = ai_client.get(f"{BASE}/me/notifications/preferences/").data
    deadline = next(c for c in data["categories"] if c["category"] == "deadline")
    assert deadline["channels"]["email"] is True and data["daily_cap"] == 10
    changed = ai_client.put(
        f"{BASE}/me/notifications/preferences/",
        {"changes": [{"category": "job_alert", "channel": "email", "enabled": True}]},
        format="json",
    )
    assert (
        next(c for c in changed.data["categories"] if c["category"] == "job_alert")["channels"]["email"]
        is True
    )
    refused = ai_client.put(
        f"{BASE}/me/notifications/preferences/",
        {"changes": [{"category": "account", "channel": "email", "enabled": False}]},
        format="json",
    )
    assert refused.status_code == 400


def test_quiet_hours_can_be_set_and_cleared_through_preferences(ai_client, user):
    set_response = ai_client.put(
        f"{BASE}/me/notifications/preferences/",
        {"changes": [], "quiet_hours": {"start": "22:00:00", "end": "07:00:00"}},
        format="json",
    )
    assert set_response.status_code == 200
    assert set_response.data["quiet_hours"] == {"start": time(22, 0), "end": time(7, 0)}
    profile = StudentProfile.objects.get(user=user)
    assert profile.quiet_hours_start.isoformat() == "22:00:00"
    assert profile.quiet_hours_end.isoformat() == "07:00:00"

    cleared = ai_client.put(
        f"{BASE}/me/notifications/preferences/",
        {"changes": [], "quiet_hours": {"start": None, "end": None}},
        format="json",
    )
    assert cleared.status_code == 200
    assert cleared.data["quiet_hours"] == {"start": None, "end": None}


def test_devices_register_move_between_accounts_and_delete(ai_client, user, django_user_model):
    first = ai_client.post(
        f"{BASE}/me/devices/",
        {"token": "tok-1", "platform": "android", "app_version": "1.0.0"},
        format="json",
    )
    assert first.status_code == 201
    other = APIClient()
    other_user = django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    other.force_authenticate(other_user)
    other.post(f"{BASE}/me/devices/", {"token": "tok-1", "platform": "android"}, format="json")
    assert Device.objects.get().user == other_user  # the phone changed hands: it follows the new login
    assert ai_client.get(f"{BASE}/me/devices/").data == []
    assert ai_client.delete(f"{BASE}/me/devices/{first.data['id']}/").status_code == 204
    assert Device.objects.count() == 1  # not yours to delete any more
