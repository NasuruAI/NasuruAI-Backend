"""WhatsApp notifications through Zoho CPaaS: the number and consent from
settings, templates per kind of message, failure handling, and deadline
reminders for Study applications."""

from datetime import timedelta
from unittest import mock

import pytest
import requests
from django.utils import timezone

from apps.accounts import otp_delivery, phone_auth
from apps.applications import reminders
from apps.applications.models import Application, ChecklistItemInstance
from apps.applications.services import generate_checklist
from apps.notifications import providers, whatsapp
from apps.notifications.models import Channel, ChannelConfig, Notification
from apps.notifications.services import notify_document_rejected
from apps.notify import services as notify
from apps.notify.models import Delivery

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me/notifications"
TEMPLATES = {"general": "tpl_general", "deadline": "tpl_deadline", "document_rejected": "tpl_rejected"}


class FakeResponse:
    def __init__(self, status=200, body=None, text=""):
        self.status_code = status
        self._body = body
        self.text = text or (str(body) if body is not None else "")

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


@pytest.fixture
def zoho(settings, monkeypatch):
    """Zoho configured, with every request captured and answered by ``zoho.reply``."""
    settings.ZOHO_WHATSAPP_API_KEY = "secret-key"
    settings.ZOHO_WHATSAPP_FROM = "+15553933381"
    settings.ZOHO_WHATSAPP_API_URL = "https://cpaas.zoho.com/v1.1/whatsapp"
    settings.ZOHO_WHATSAPP_TEMPLATES = dict(TEMPLATES)
    settings.FRONTEND_BASE_URL = "https://nasuru.com"

    class Recorder:
        calls: list = []
        reply = FakeResponse(200, {"data": [{"message_id": "zoho-123"}]})

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "headers": headers, "json": json})
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    recorder = Recorder()
    recorder.calls = []
    monkeypatch.setattr(whatsapp.requests, "post", recorder.post)
    return recorder


@pytest.fixture
def connected(ai_user, zoho):
    whatsapp.connect(ai_user, "0801 234 5678")
    return ai_user


def send_due():
    for delivery in Delivery.objects.filter(state="queued", not_before__lte=timezone.now()):
        notify.send(delivery.pk)


# --- Numbers --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("typed", "expected"),
    [
        ("0801 234 5678", "+2348012345678"),
        ("+234 801-234-5678", "+2348012345678"),
        ("002348012345678", "+2348012345678"),
        ("+44 7911 123456", "+447911123456"),
    ],
)
def test_numbers_are_saved_in_international_form(typed, expected):
    assert whatsapp.normalise(typed) == expected


@pytest.mark.parametrize("typed", ["", "hello", "12345", "+234 801"])
def test_numbers_that_cannot_be_messaged_are_refused(typed):
    with pytest.raises(whatsapp.InvalidNumber):
        whatsapp.normalise(typed)


# --- Settings: the number and consent ------------------------------------------------------------


def code_for(number: str) -> str:
    """Ask for a code for ``number`` the way the settings screen does, and read it."""
    sent: list[str] = []
    with mock.patch.object(otp_delivery, "send", lambda channel, phone, code: sent.append(code)):
        phone_auth.request_code(number)
    return sent[-1]


def test_a_number_can_be_saved_before_whatsapp_is_live_and_is_used_once_it_is(ai_client, ai_user, settings):
    body = ai_client.get(f"{BASE}/preferences/").json()
    assert body["whatsapp"]["available"] is False
    saved = ai_client.put(
        f"{BASE}/whatsapp/",
        {"number": "08012345678", "consent": True, "code": code_for("08012345678")},
        format="json",
    )
    assert saved.status_code == 200
    assert saved.json()["whatsapp"]["opted_in"] is True
    # Nothing goes to WhatsApp yet, and there's nothing to test.
    assert "whatsapp" not in notify.channels_for(ai_user, "deadline")
    assert ai_client.post(f"{BASE}/whatsapp/test/").json()["code"] == "whatsapp_unavailable"

    # Zoho is configured: the saved number starts receiving, with no new step.
    settings.ZOHO_WHATSAPP_API_KEY = "key"
    settings.ZOHO_WHATSAPP_FROM = "+15553933381"
    settings.ZOHO_WHATSAPP_TEMPLATES = {"general": "tpl_general"}
    assert "whatsapp" in notify.channels_for(ai_user, "deadline")


def test_the_general_template_is_required_before_the_channel_is_offered(settings, zoho):
    settings.ZOHO_WHATSAPP_TEMPLATES = {"deadline": "tpl_deadline"}
    assert whatsapp.is_configured() is False


def test_a_candidate_adds_their_number_and_consents(ai_client, ai_user, zoho):
    refused = ai_client.put(f"{BASE}/whatsapp/", {"number": "08012345678", "consent": False}, format="json")
    assert refused.status_code == 400 and "consent" in refused.json()

    invalid = ai_client.put(f"{BASE}/whatsapp/", {"number": "12345", "consent": True}, format="json")
    assert invalid.status_code == 400 and invalid.json()["code"] == "invalid_number"

    saved = ai_client.put(
        f"{BASE}/whatsapp/",
        {"number": "0801 234 5678", "consent": True, "code": code_for("0801 234 5678")},
        format="json",
    )
    assert saved.status_code == 200
    body = saved.json()
    assert body["whatsapp"]["number"] == "+2348012345678"
    assert body["whatsapp"]["number_display"] == "+234 801 234 5678"
    assert body["whatsapp"]["opted_in"] is True
    assert {c["channel"]: c["connected"] for c in body["channels"]}["whatsapp"] is True
    # Deadlines reach WhatsApp by default once connected.
    deadlines = next(c for c in body["categories"] if c["category"] == "deadline")
    assert deadlines["channels"]["whatsapp"] is True

    ai_user.student_profile.refresh_from_db()
    assert ai_user.student_profile.whatsapp == "+2348012345678"


def test_a_new_number_needs_the_code_we_sent_it(ai_client, ai_user, zoho):
    unproven = ai_client.put(f"{BASE}/whatsapp/", {"number": "08012345678", "consent": True}, format="json")
    assert unproven.status_code == 400 and unproven.json()["code"] == "code_required"

    real = code_for("08012345678")
    guess = "000000" if real != "000000" else "111111"
    wrong = ai_client.put(
        f"{BASE}/whatsapp/", {"number": "08012345678", "consent": True, "code": guess}, format="json"
    )
    assert wrong.status_code == 400 and wrong.json()["code"] == "invalid_code"
    ai_user.student_profile.refresh_from_db()
    assert ai_user.student_profile.whatsapp_opted_in_at is None

    right = ai_client.put(
        f"{BASE}/whatsapp/", {"number": "08012345678", "consent": True, "code": real}, format="json"
    )
    assert right.status_code == 200 and right.json()["whatsapp"]["opted_in"] is True


def test_the_verified_sign_in_number_is_offered_and_needs_no_code(ai_client, ai_user, zoho):
    ai_user.phone_e164 = "+2348012345678"
    ai_user.phone_verified_at = timezone.now()
    ai_user.save(update_fields=["phone_e164", "phone_verified_at"])

    state = ai_client.get(f"{BASE}/preferences/").json()["whatsapp"]
    assert state["account_number"] == "+2348012345678"
    assert state["account_number_display"] == "+234 801 234 5678"

    saved = ai_client.put(f"{BASE}/whatsapp/", {"number": "0801 234 5678", "consent": True}, format="json")
    assert saved.status_code == 200 and saved.json()["whatsapp"]["number"] == "+2348012345678"


def test_an_unverified_sign_in_number_still_needs_a_code(ai_client, ai_user, zoho):
    ai_user.phone_e164 = "+2348012345678"
    ai_user.save(update_fields=["phone_e164"])
    assert ai_client.get(f"{BASE}/preferences/").json()["whatsapp"]["account_number"] == ""
    response = ai_client.put(f"{BASE}/whatsapp/", {"number": "08012345678", "consent": True}, format="json")
    assert response.json()["code"] == "code_required"


def test_turning_whatsapp_off_stops_messages(ai_client, connected):
    body = ai_client.delete(f"{BASE}/whatsapp/").json()
    assert body["whatsapp"]["opted_in"] is False
    assert "whatsapp" not in notify.channels_for(connected, "deadline")


def test_whatsapp_can_be_switched_off_for_everyone_by_staff(connected):
    ChannelConfig.objects.create(channel=Channel.WHATSAPP, is_enabled=False)
    assert whatsapp.state(connected)["available"] is False
    assert "whatsapp" not in notify.channels_for(connected, "deadline")


def test_a_test_message_shows_whatsapp_working(ai_client, connected, zoho):
    response = ai_client.post(f"{BASE}/whatsapp/test/")
    assert response.status_code == 200, response.json()
    assert "+234 801 234 5678" in response.json()["detail"]
    call = zoho.calls[-1]
    assert call["json"]["template_key"] == "tpl_general"
    assert call["json"]["to"] == "+2348012345678"
    assert call["headers"]["Authorization"] == "Zoho-enczapikey secret-key"
    record = Notification.objects.get(channel=Channel.WHATSAPP)
    assert record.status == Notification.Status.SENT


def test_a_failed_test_message_says_why(ai_client, connected, zoho):
    zoho.reply = FakeResponse(400, {"error": {"message": "Recipient is not a WhatsApp user"}})
    response = ai_client.post(f"{BASE}/whatsapp/test/")
    assert response.status_code == 502
    assert "number you use on WhatsApp" in response.json()["detail"]
    record = Notification.objects.get(channel=Channel.WHATSAPP)
    assert record.status == Notification.Status.FAILED and "not a WhatsApp user" in record.error


def test_a_test_needs_a_saved_number(ai_client, zoho):
    response = ai_client.post(f"{BASE}/whatsapp/test/")
    assert response.status_code == 400 and response.json()["code"] == "not_connected"


# --- Templates ------------------------------------------------------------------------------------


def schedule_deadline(user, **extra):
    return notify.schedule(
        user,
        key="deadline:app1:2027-06-30:d7",
        category="deadline",
        subject="7 days left: Data Analyst",
        body="Applications for Data Analyst at Acme close on 30 June 2027.\n\nDon't miss it.",
        action_url="/applications/app1",
        **extra,
    )


def test_a_deadline_uses_its_own_template_with_its_fields(connected, zoho):
    schedule_deadline(
        connected,
        template="deadline",
        context={"title": "Data Analyst", "organisation": "Acme", "date": "30 June 2027", "days": 7},
    )
    send_due()
    sent = [c["json"] for c in zoho.calls]
    assert len(sent) == 1
    assert sent[0]["template_key"] == "tpl_deadline"
    assert sent[0]["merge_info"] == {
        "name": "Chidinma",
        "link": "https://nasuru.com/ai/applications/app1",
        "title": "Data Analyst",
        "organisation": "Acme",
        "date": "30 June 2027",
        "days": "7",
    }
    delivery = Delivery.objects.get(channel="whatsapp")
    assert delivery.state == "sent"
    assert Notification.objects.get(channel=Channel.WHATSAPP).template_key == "deadline"


def test_without_its_own_template_a_message_uses_the_general_one(settings, connected, zoho):
    settings.ZOHO_WHATSAPP_TEMPLATES = {"general": "tpl_general"}
    schedule_deadline(connected, template="deadline", context={"title": "Data Analyst"})
    send_due()
    merge = zoho.calls[0]["json"]["merge_info"]
    assert zoho.calls[0]["json"]["template_key"] == "tpl_general"
    assert merge["title"] == "7 days left: Data Analyst"
    # Template values can't hold line breaks.
    assert merge["message"] == "Applications for Data Analyst at Acme close on 30 June 2027. Don't miss it."


@pytest.mark.parametrize(
    ("given", "link"),
    [
        ("/applications/app1", "https://nasuru.com/ai/applications/app1"),
        ("/ai/my-application/a1", "https://nasuru.com/ai/my-application/a1"),
        ("", "https://nasuru.com/ai"),
        ("https://nasuru.com/ai/billing", "https://nasuru.com/ai/billing"),
    ],
)
def test_links_open_the_app_on_nasuru_com(zoho, given, link):
    assert whatsapp.absolute(given) == link


def test_values_are_one_line_and_never_empty():
    assert whatsapp.clean("a\n\n b\t\tc") == "a b c"
    assert whatsapp.clean("") == "-"
    assert len(whatsapp.clean("x" * 2000)) == whatsapp.MAX_FIELD


def test_agency_notifications_reach_whatsapp_too(connected, zoho, application, monkeypatch):
    sent = []
    monkeypatch.setattr("apps.notifications.services._queue", sent.append)
    application.student = connected.student_profile
    application.save()
    generate_checklist(application)
    item = ChecklistItemInstance.objects.filter(checklist__application=application).first()

    notify_document_rejected(item, "The scan is blurred.")
    record = next(n for n in sent if n.channel == Channel.WHATSAPP)
    providers.send(record)
    call = zoho.calls[-1]["json"]
    assert call["template_key"] == "tpl_rejected"
    assert call["merge_info"]["item"] == item.label
    assert call["merge_info"]["reason"] == "The scan is blurred."


# --- Failures -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "state"),
    [
        (FakeResponse(400, {"error": "invalid template"}), "failed"),
        (FakeResponse(401, {"error": "unauthorised"}), "failed"),
        (FakeResponse(200, {"status": "failure", "message": "number not on WhatsApp"}), "failed"),
        (FakeResponse(429, text="slow down"), "queued"),
        (FakeResponse(503, text="unavailable"), "queued"),
        (requests.ConnectionError("down"), "queued"),
    ],
)
def test_permanent_failures_stop_and_temporary_ones_retry(connected, zoho, reply, state):
    zoho.reply = reply
    schedule_deadline(connected)
    send_due()
    delivery = Delivery.objects.get(channel="whatsapp")
    assert delivery.state == state
    if state == "queued":
        assert delivery.not_before > timezone.now()  # backed off, will retry
    assert delivery.error


def test_the_message_id_is_kept(connected, zoho):
    schedule_deadline(connected)
    send_due()
    assert Delivery.objects.get(channel="whatsapp").state == "sent"
    assert whatsapp._message_id({"data": [{"message_id": "zoho-123"}]}) == "zoho-123"
    assert whatsapp._message_id({"request_id": "r-9"}) == "r-9"


def test_nothing_is_sent_without_consent(ai_user, zoho):
    ai_user.student_profile.whatsapp = "+2348012345678"
    ai_user.student_profile.save()
    assert "whatsapp" not in notify.channels_for(ai_user, "deadline")
    record = Notification(recipient=ai_user, channel=Channel.WHATSAPP, body="x")
    with pytest.raises(providers.ChannelNotConfigured, match="opted in"):
        providers.send(record)
    assert zoho.calls == []


# --- Study application deadlines -----------------------------------------------------------------


@pytest.fixture
def study_app(application, connected):
    application.student = connected.student_profile
    application.save()
    return application


def deadline_in(app, days):
    app.programme.application_deadline = timezone.localdate() + timedelta(days=days)
    app.programme.save()


def keys(state="queued"):
    return sorted(
        set(
            Delivery.objects.filter(dedupe_key__startswith="study-deadline:", state=state).values_list(
                "dedupe_key", flat=True
            )
        )
    )


def test_a_study_application_is_reminded_before_its_deadline(study_app, zoho):
    deadline_in(study_app, 20)
    # d14, d7, d3 and d1 ahead, and d30 (already passed) sent now saying 20 days.
    assert reminders.sync(study_app) == 5
    deadline = study_app.programme.application_deadline
    thresholds = sorted(int(k.rsplit(":d", 1)[1]) for k in keys())
    assert thresholds == [1, 3, 7, 14, 30]
    channels = set(
        Delivery.objects.filter(dedupe_key__contains=str(deadline)).values_list("channel", flat=True)
    )
    assert {"in_app", "whatsapp"} <= channels

    # Running again adds nothing.
    before = Delivery.objects.count()
    reminders.sync(study_app)
    assert Delivery.objects.count() == before


def test_an_application_started_days_before_the_deadline_hears_today(study_app, zoho):
    deadline_in(study_app, 5)
    reminders.sync(study_app)
    now_rows = Delivery.objects.filter(channel="whatsapp", not_before__lte=timezone.now())
    assert now_rows.count() == 1
    assert now_rows.get().context["days"] == "5"
    send_due()
    assert zoho.calls[-1]["json"]["template_key"] == "tpl_deadline"
    assert zoho.calls[-1]["json"]["merge_info"]["days"] == "5"


def test_a_moved_deadline_drops_the_old_reminders(study_app):
    deadline_in(study_app, 20)
    reminders.sync(study_app)
    old = study_app.programme.application_deadline
    deadline_in(study_app, 40)
    reminders.sync(study_app)
    assert all(str(old) in k for k in keys("suppressed"))
    assert keys() and all(str(study_app.programme.application_deadline) in k for k in keys())


def test_submitting_stops_the_reminders(study_app):
    deadline_in(study_app, 20)
    reminders.sync(study_app)
    study_app.set_status(Application.Status.SUBMITTED)
    reminders.sync(study_app)
    assert keys() == []


def test_the_daily_run_cleans_up_closed_applications(study_app):
    deadline_in(study_app, 20)
    reminders.schedule_all()
    assert keys()
    Application.objects.filter(pk=study_app.pk).update(status=Application.Status.WITHDRAWN)
    result = reminders.schedule_all()
    assert result["cancelled"] > 0 and keys() == []


def test_starting_an_application_schedules_its_reminders(
    as_student, school, programme, requirement_set, django_capture_on_commit_callbacks
):
    programme.application_deadline = timezone.localdate() + timedelta(days=45)
    programme.save()
    with django_capture_on_commit_callbacks(execute=True):
        response = as_student.post(
            "/api/applications/",
            {"school": str(school.pk), "programme": str(programme.pk), "intake": "October 2027"},
            format="json",
        )
    assert response.status_code == 201
    assert keys(), "reminders are scheduled when the application is created"
