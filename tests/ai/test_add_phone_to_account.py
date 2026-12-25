"""Accounts made with an email before phone sign-in add and verify a number."""

from unittest import mock

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient

from apps.accounts import otp_delivery
from apps.accounts.models import PhoneOtp

pytestmark = pytest.mark.django_db

CODE_URL = "/api/auth/phone/code/"
ADD_URL = "/api/auth/me/phone/"
NUMBER = "0803 123 4567"
E164 = "+2348031234567"


@pytest.fixture
def sent(no_throttling):
    outbox = []
    with mock.patch.object(
        otp_delivery, "send", lambda channel, phone, code: outbox.append((channel, phone, code))
    ):
        yield outbox


def _client_for(user) -> APIClient:
    client = APIClient()
    client.force_authenticate(user)
    return client


@pytest.fixture
def email_user():
    return get_user_model().objects.create_user(email="ada@example.com", password="x" * 12, first_name="Ada")


def _add(client, sent, **extra):
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    return client.post(ADD_URL, {"phone": NUMBER, "code": sent[-1][2], **extra}, format="json")


def test_an_email_account_adds_and_verifies_its_number(email_user, sent):
    response = _add(_client_for(email_user), sent)
    assert response.status_code == 200
    assert response.json()["phone_e164"] == E164 and response.json()["phone_verified_at"]
    email_user.refresh_from_db()
    assert email_user.phone_e164 == E164 and email_user.phone == E164
    assert PhoneOtp.objects.filter(used_at__isnull=True).count() == 0


def test_the_number_then_signs_in_to_the_same_account(email_user, sent, client):
    _add(_client_for(email_user), sent)
    PhoneOtp.objects.all().delete()
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    signed_in = client.post("/api/auth/phone/verify/", {"phone": NUMBER, "code": sent[-1][2]}, format="json")
    assert signed_in.status_code == 200 and signed_in.json()["user"]["id"] == str(email_user.pk)


def test_a_wrong_code_is_refused_and_counted(email_user, sent):
    client = _client_for(email_user)
    client.post(CODE_URL, {"phone": NUMBER}, format="json")
    wrong = "000000" if sent[-1][2] != "000000" else "111111"
    response = client.post(ADD_URL, {"phone": NUMBER, "code": wrong}, format="json")
    assert response.status_code == 400 and response.json()["code"] == "invalid_code"
    assert PhoneOtp.objects.get().wrong_attempts == 1
    email_user.refresh_from_db()
    assert email_user.phone_e164 is None


def test_a_number_on_another_account_is_refused_after_a_correct_code(email_user, sent):
    get_user_model().objects.create_phone_user(E164)
    response = _add(_client_for(email_user), sent)
    assert response.status_code == 409 and response.json()["code"] == "phone_taken"
    email_user.refresh_from_db()
    assert email_user.phone_e164 is None


def test_whatsapp_updates_are_switched_on_when_asked(email_user, sent):
    response = _add(_client_for(email_user), sent, whatsapp_updates=True)
    assert response.status_code == 200
    email_user.student_profile.refresh_from_db()
    assert email_user.student_profile.whatsapp == E164
    assert email_user.student_profile.whatsapp_opted_in_at is not None


def test_whatsapp_updates_stay_off_unless_asked(email_user, sent):
    _add(_client_for(email_user), sent)
    email_user.student_profile.refresh_from_db()
    assert email_user.student_profile.whatsapp_opted_in_at is None


def test_signing_in_is_required(client):
    assert client.post(ADD_URL, {"phone": NUMBER, "code": "123456"}, format="json").status_code == 401
