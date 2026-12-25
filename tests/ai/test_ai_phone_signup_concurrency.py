"""US-001 races: one number, one account, however the requests collide."""

from collections import Counter
from unittest import mock

import pytest

from apps.accounts import otp_delivery, phone_auth
from apps.accounts.models import PhoneOtp, User

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]

E164 = "+2348031234567"


def test_two_verifications_of_one_number_create_exactly_one_account(run_concurrently):
    codes = []
    with mock.patch.object(otp_delivery, "send", lambda channel, phone, code: codes.append(code)):
        phone_auth.request_code(E164)
        PhoneOtp.objects.update(created_at=PhoneOtp.objects.get().created_at - phone_auth.RESEND_AFTER)
        phone_auth.request_code(E164)

    def verify(i):
        return phone_auth.verify_code(E164, codes[i % len(codes)], accept_terms=True).created

    results, errors = run_concurrently(verify, 2)
    assert User.objects.filter(phone_e164=E164).count() == 1
    # One created it; the other either signed in to it or found its code spent.
    outcomes = Counter(
        "created" if r is True else "signed_in" if r is False else type(e).__name__
        for r, e in zip(results, errors, strict=True)
    )
    assert outcomes["created"] == 1
    assert all(e is None or isinstance(e, phone_auth.PhoneAuthError) for e in errors)


def test_a_burst_of_requests_sends_one_code(run_concurrently):
    """The per-number lock serialises the burst: the first sends, and every other
    is told to give that code a minute (so the hourly cap is never reached)."""
    sent = []
    with mock.patch.object(otp_delivery, "send", lambda channel, phone, code: sent.append(code)):

        def ask(i):
            try:
                phone_auth.request_code(E164)
                return "sent"
            except phone_auth.PhoneAuthError as error:
                return error.code

        results, errors = run_concurrently(ask, 12)
    assert errors == [None] * 12
    assert Counter(results) == {"sent": 1, "too_soon": 11}
    assert PhoneOtp.objects.count() == 1 == len(sent)
