"""US-001: sign up with my phone number (M0-1)."""

from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts import otp_delivery, phone_auth
from apps.accounts.models import PhoneOtp, User

pytestmark = pytest.mark.django_db

CODE_URL = "/api/auth/phone/code/"
VERIFY_URL = "/api/auth/phone/verify/"
NUMBER = "0803 123 4567"
E164 = "+2348031234567"


@pytest.fixture
def sent(no_throttling):
    """Capture codes instead of sending them: ``sent[-1]`` is ``(channel, phone, code)``."""
    outbox = []
    with mock.patch.object(
        otp_delivery, "send", lambda channel, phone, code: outbox.append((channel, phone, code))
    ):
        yield outbox


@pytest.fixture
def client():
    return APIClient()


def _age_codes(minutes: float) -> None:
    PhoneOtp.objects.update(created_at=timezone.now() - timedelta(minutes=minutes))


# --- Normalisation ------------------------------------------------------------


@pytest.mark.parametrize("typed", ["08031234567", "2348031234567", "+234 803 123 4567", "0803-123-4567"])
def test_every_way_of_typing_a_nigerian_number_is_one_number(typed):
    assert phone_auth.normalize(typed) == E164


@pytest.mark.parametrize("typed", ["12345", "", "not a number", "+2341234"])
def test_invalid_numbers_are_refused(typed):
    with pytest.raises(phone_auth.InvalidNumber):
        phone_auth.normalize(typed)


def test_an_invalid_number_is_a_400(client, sent):
    response = client.post(CODE_URL, {"phone": "12345"}, format="json")
    assert response.status_code == 400
    assert response.json()["code"] == "invalid_phone"
    assert sent == []


# --- Sign up and sign in ------------------------------------------------------


def test_a_new_number_signs_up_after_accepting_the_terms(client, sent):
    response = client.post(CODE_URL, {"phone": NUMBER}, format="json")
    assert response.status_code == 200
    channel, phone, code = sent[-1]
    assert (channel, phone) == ("sms", E164)

    first = client.post(VERIFY_URL, {"phone": NUMBER, "code": code}, format="json")
    assert first.status_code == 400
    assert first.json()["code"] == "terms_required"
    assert not User.objects.filter(phone_e164=E164).exists()

    second = client.post(
        VERIFY_URL,
        {"phone": NUMBER, "code": code, "accept_terms": True, "first_name": "Emeka"},
        format="json",
    )
    assert second.status_code == 201
    body = second.json()
    assert body["created"] is True
    assert body["tokens"]["access"] and body["tokens"]["refresh"]
    assert body["user"]["phone_e164"] == E164
    assert body["user"]["email"] is None

    user = User.objects.get(phone_e164=E164)
    assert user.email is None
    assert user.phone_verified_at is not None
    assert user.accepted_terms_at is not None and user.accepted_privacy_at is not None
    assert not user.has_usable_password()
    assert user.first_name == "Emeka"
    assert str(user) == "Emeka"


def test_an_existing_number_signs_in_without_the_terms(client, sent):
    existing = User.objects.create_phone_user(E164, first_name="Ada")
    client.post(CODE_URL, {"phone": "+2348031234567"}, format="json")
    response = client.post(VERIFY_URL, {"phone": "08031234567", "code": sent[-1][2]}, format="json")
    assert response.status_code == 200
    assert response.json()["created"] is False
    assert response.json()["user"]["id"] == str(existing.pk)


def test_the_access_token_authenticates(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    tokens = client.post(
        VERIFY_URL, {"phone": NUMBER, "code": sent[-1][2], "accept_terms": True}, format="json"
    ).json()["tokens"]
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {tokens['access']}")
    me = client.get("/api/auth/me/")
    assert me.status_code == 200
    assert me.json()["user"]["phone_e164"] == E164
    assert "student" in me.json()  # a phone account is a student like any other


# --- Codes --------------------------------------------------------------------


def test_only_a_hash_of_the_code_is_stored(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    code = sent[-1][2]
    otp = PhoneOtp.objects.get()
    assert code not in otp.code_hash
    assert len(otp.code_hash) == 64


def test_a_code_works_once(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    code = sent[-1][2]
    assert (
        client.post(
            VERIFY_URL, {"phone": NUMBER, "code": code, "accept_terms": True}, format="json"
        ).status_code
        == 201
    )
    again = client.post(VERIFY_URL, {"phone": NUMBER, "code": code}, format="json")
    assert again.status_code == 400
    assert again.json()["code"] == "invalid_code"


def test_an_expired_code_is_refused(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    PhoneOtp.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
    response = client.post(
        VERIFY_URL, {"phone": NUMBER, "code": sent[-1][2], "accept_terms": True}, format="json"
    )
    assert response.json()["code"] == "invalid_code"


def test_five_wrong_guesses_kill_the_code_even_for_the_right_one(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    right = sent[-1][2]
    wrong = "000000" if right != "000000" else "111111"
    for _ in range(phone_auth.MAX_WRONG_ATTEMPTS):
        assert client.post(VERIFY_URL, {"phone": NUMBER, "code": wrong}, format="json").status_code == 400
    response = client.post(VERIFY_URL, {"phone": NUMBER, "code": right, "accept_terms": True}, format="json")
    assert response.json()["code"] == "invalid_code"
    assert not User.objects.exists()


def test_a_wrong_guess_counts_against_every_live_code(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    _age_codes(2)
    client.post(CODE_URL, {"phone": NUMBER, "channel": "whatsapp"}, format="json")
    client.post(VERIFY_URL, {"phone": NUMBER, "code": "999999"}, format="json")
    assert set(PhoneOtp.objects.values_list("wrong_attempts", flat=True)) <= {1} | (
        {0} if any(c == "999999" for *_, c in sent) else set()
    )


def test_either_live_code_works_and_both_are_spent(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    sms_code = sent[-1][2]
    _age_codes(2)
    client.post(CODE_URL, {"phone": NUMBER, "channel": "whatsapp"}, format="json")
    whatsapp_code = sent[-1][2]
    assert (
        client.post(
            VERIFY_URL, {"phone": NUMBER, "code": sms_code, "accept_terms": True}, format="json"
        ).status_code
        == 201
    )
    assert PhoneOtp.objects.filter(used_at__isnull=True).count() == 0
    if whatsapp_code != sms_code:
        late = client.post(VERIFY_URL, {"phone": NUMBER, "code": whatsapp_code}, format="json")
        assert late.json()["code"] == "invalid_code"


# --- Delivery: SMS first, WhatsApp after 60 s --------------------------------


def test_the_response_says_when_whatsapp_can_be_offered(client, sent):
    before = timezone.now()
    body = client.post(CODE_URL, {"phone": NUMBER}, format="json").json()
    offered = timezone.datetime.fromisoformat(body["whatsapp_available_at"])
    assert timedelta(seconds=59) <= offered - before <= timedelta(seconds=62)


def test_whatsapp_is_refused_before_an_sms_has_had_60_seconds(client, sent):
    no_sms = client.post(CODE_URL, {"phone": NUMBER, "channel": "whatsapp"}, format="json")
    assert no_sms.status_code == 429
    assert no_sms.json()["code"] == "whatsapp_not_yet"

    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    too_soon = client.post(CODE_URL, {"phone": NUMBER, "channel": "whatsapp"}, format="json")
    assert too_soon.status_code == 429
    assert "retry_at" in too_soon.json()
    assert int(too_soon["Retry-After"]) <= 60


def test_whatsapp_is_sent_once_the_sms_has_had_60_seconds(client, sent):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    _age_codes(1.1)
    response = client.post(CODE_URL, {"phone": NUMBER, "channel": "whatsapp"}, format="json")
    assert response.status_code == 200
    assert sent[-1][0] == "whatsapp"


# --- Five codes an hour --------------------------------------------------------


def test_the_sixth_code_in_an_hour_is_refused_with_the_time_to_retry(client, sent):
    for _ in range(phone_auth.MAX_CODES_PER_HOUR):
        assert client.post(CODE_URL, {"phone": NUMBER}, format="json").status_code == 200
    sixth = client.post(CODE_URL, {"phone": NUMBER}, format="json")
    assert sixth.status_code == 429
    body = sixth.json()
    assert body["code"] == "too_many_codes"
    assert "You can ask again at" in body["detail"]
    retry_at = timezone.datetime.fromisoformat(body["retry_at"])
    assert timedelta(minutes=59) < retry_at - timezone.now() <= timedelta(hours=1)
    assert int(sixth["Retry-After"]) > 3500
    assert len(sent) == phone_auth.MAX_CODES_PER_HOUR


def test_the_limit_is_per_number_however_it_is_typed(client, sent):
    for typed in ["08031234567", "+2348031234567", "2348031234567", "0803 123 4567", "0803-123-4567"]:
        client.post(CODE_URL, {"phone": typed}, format="json")
    assert client.post(CODE_URL, {"phone": "08031234567"}, format="json").status_code == 429
    assert client.post(CODE_URL, {"phone": "08039999999"}, format="json").status_code == 200


def test_codes_older_than_an_hour_no_longer_count(client, sent):
    for _ in range(phone_auth.MAX_CODES_PER_HOUR):
        client.post(CODE_URL, {"phone": NUMBER}, format="json")
    _age_codes(61)
    assert client.post(CODE_URL, {"phone": NUMBER}, format="json").status_code == 200


def test_a_failed_send_is_a_503_and_does_not_count(client, no_throttling):
    def fail(*args):
        raise otp_delivery.DeliveryFailed("provider down")

    with mock.patch.object(otp_delivery, "send", fail):
        response = client.post(CODE_URL, {"phone": NUMBER}, format="json")
    assert response.status_code == 503
    assert response.json()["code"] == "delivery_failed"
    assert not PhoneOtp.objects.exists()


def test_one_address_cycling_numbers_hits_the_ip_throttle(client, settings):
    # The configured rate, not an override: DRF binds throttle rates at import.
    limit = int(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["phone_otp"].split("/")[0])
    with mock.patch.object(otp_delivery, "send", lambda *a: None):
        codes = [
            client.post(CODE_URL, {"phone": f"080312{i:05d}"}, format="json").status_code
            for i in range(limit + 1)
        ]
    assert codes[:limit] == [200] * limit
    assert codes[limit] == 429


# --- Providers -----------------------------------------------------------------


def test_the_console_backend_refuses_in_a_deployed_environment(settings):
    settings.PHONE_OTP_SMS_BACKEND = "console"
    settings.ENVIRONMENT = "production"
    with pytest.raises(otp_delivery.DeliveryFailed, match="console"):
        otp_delivery.send("sms", E164, "123456")


def test_termii_is_called_on_the_dnd_route(settings):
    settings.PHONE_OTP_SMS_BACKEND = "termii"
    settings.TERMII_API_KEY = "test-key"
    with mock.patch("apps.accounts.otp_delivery.requests.post") as post:
        post.return_value.status_code = 200
        otp_delivery.send("sms", E164, "123456")
    url, kwargs = post.call_args.args[0], post.call_args.kwargs
    assert url == "https://api.ng.termii.com/api/sms/send"
    assert kwargs["json"]["to"] == "2348031234567"
    assert kwargs["json"]["channel"] == "dnd"
    assert "123456" in kwargs["json"]["sms"]


def test_a_termii_refusal_is_a_delivery_failure(settings):
    settings.PHONE_OTP_SMS_BACKEND = "termii"
    settings.TERMII_API_KEY = "test-key"
    with mock.patch("apps.accounts.otp_delivery.requests.post") as post:
        post.return_value.status_code = 401
        with pytest.raises(otp_delivery.DeliveryFailed):
            otp_delivery.send("sms", E164, "123456")


def test_whatsapp_needs_the_channel_and_a_template(settings):
    settings.WHATSAPP_OTP_TEMPLATE = ""
    with pytest.raises(otp_delivery.DeliveryFailed, match="WHATSAPP_OTP_TEMPLATE"):
        otp_delivery.send("whatsapp", E164, "123456")


def test_old_code_rows_are_purged():
    PhoneOtp.objects.create(phone_e164=E164, channel="sms", code_hash="x" * 64, expires_at=timezone.now())
    _age_codes(60 * 25)
    assert phone_auth.purge_old_codes() == 1


# --- Accounts without an email -------------------------------------------------


def test_phone_accounts_coexist_without_emails():
    User.objects.create_phone_user("+2348031111111")
    User.objects.create_phone_user("+2348032222222")
    assert User.objects.filter(email__isnull=True).count() == 2


def test_an_email_account_still_saves_its_email_lowercased():
    user = User.objects.create_user("Mixed@Example.COM", "a-strong-password")
    assert user.email == "mixed@example.com"
