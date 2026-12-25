"""Sign up and sign in with a phone number and a one-time code (US-001, M0-1).

One flow does both: request a code, then verify it. A verified number with no
account becomes a new student account; a verified number with an account signs
it in. Nothing before a correct code reveals which of the two it is.

The rules the story sets, and where each is enforced:

* A code arrives on WhatsApp; SMS is the fallback where an SMS provider is set
  up (``channels`` in the response lists what can deliver, first choice
  first). A new code, on either channel, can be asked for once 60 s have
  passed (``resend_available_at``, checked again on request).
* At most five codes per number per hour. The sixth request is told when it can
  try again. The count is taken under a per-number advisory lock, so parallel
  requests cannot slip past it.
* Two verifications of one number at the same moment create exactly one
  account: ``User.phone_e164`` is unique, and the loser of the race signs in to
  the winner's account.

Codes are six digits, stored as an HMAC keyed with SECRET_KEY, valid for ten
minutes, single-use, and dead after five wrong guesses across the number's
live codes.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

import phonenumbers
from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import F
from django.utils import timezone

from . import otp_delivery
from .consent import CURRENT_PRIVACY_VERSION, CURRENT_TERMS_VERSION
from .models import PhoneOtp, User

CODE_TTL = timedelta(minutes=10)
MAX_CODES_PER_HOUR = 5
MAX_WRONG_ATTEMPTS = 5
RESEND_AFTER = timedelta(seconds=60)


CHANNEL_NAMES: dict[str, str] = {PhoneOtp.Channel.WHATSAPP: "WhatsApp", PhoneOtp.Channel.SMS: "SMS"}


class PhoneAuthError(Exception):
    """A refusal the client shows as it is. ``code`` is stable for branching."""

    def __init__(self, message: str, *, code: str, retry_at: datetime | None = None):
        super().__init__(message)
        self.code = code
        self.retry_at = retry_at


class InvalidNumber(PhoneAuthError):
    def __init__(self):
        super().__init__("Enter a valid mobile number, e.g. 0803 123 4567.", code="invalid_phone")


@dataclass
class CodeSent:
    channel: str
    expires_at: datetime
    resend_available_at: datetime
    channels: list[str]

    @property
    def whatsapp_available_at(self) -> datetime:
        """The old name of ``resend_available_at``, for clients not yet updated."""
        return self.resend_available_at


@dataclass
class Verified:
    user: User
    created: bool


def normalize(raw: str) -> str:
    """Any way a person types a number -> E.164, or :class:`InvalidNumber`.
    Numbers without a country code are read as Nigerian."""
    region = getattr(settings, "PHONE_DEFAULT_REGION", "NG")
    try:
        number = phonenumbers.parse((raw or "").strip(), region)
    except phonenumbers.NumberParseException as exc:
        raise InvalidNumber() from exc
    if not phonenumbers.is_valid_number(number):
        raise InvalidNumber()
    if phonenumbers.number_type(number) not in (
        phonenumbers.PhoneNumberType.MOBILE,
        phonenumbers.PhoneNumberType.FIXED_LINE_OR_MOBILE,
    ):
        raise InvalidNumber()
    return phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)


def _hash(phone: str, code: str) -> str:
    key = settings.SECRET_KEY.encode()
    return hmac.new(key, f"{phone}:{code}".encode(), hashlib.sha256).hexdigest()


def _lock(phone: str) -> None:
    """Serialise everything for one number inside the current transaction."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"phone-otp:{phone}"])


def request_code(raw_phone: str, *, channel: str = "", ip: str | None = None) -> CodeSent:
    """Create and send a code, on ``channel`` or the first choice when it's
    blank. Raises :class:`PhoneAuthError` when the number, the channel, the
    hourly limit or the wait between codes says no."""
    phone = normalize(raw_phone)
    if channel and channel not in PhoneOtp.Channel.values:
        raise PhoneAuthError("Choose WhatsApp or SMS.", code="invalid_channel")
    channels = otp_delivery.available_channels()
    if not channels:
        raise PhoneAuthError(
            "We can't send sign-in codes just now. Try again in a few minutes.", code="delivery_failed"
        )
    channel = channel or channels[0]
    if channel not in channels:
        other = CHANNEL_NAMES[channels[0]]
        raise PhoneAuthError(
            f"We can't send codes by {CHANNEL_NAMES[channel]} at the moment. Ask for it on {other}.",
            code="channel_unavailable",
        )
    now = timezone.now()
    code = f"{secrets.randbelow(1_000_000):06d}"

    with transaction.atomic():
        _lock(phone)
        recent = list(
            PhoneOtp.objects.filter(phone_e164=phone, created_at__gte=now - timedelta(hours=1))
            .order_by("created_at")
            .values_list("created_at", "channel")
        )
        if len(recent) >= MAX_CODES_PER_HOUR:
            retry_at = recent[-MAX_CODES_PER_HOUR][0] + timedelta(hours=1)
            raise PhoneAuthError(
                f"Too many codes for this number. You can ask again at {timezone.localtime(retry_at):%H:%M}.",
                code="too_many_codes",
                retry_at=retry_at,
            )
        if recent and now < recent[-1][0] + RESEND_AFTER:
            raise PhoneAuthError(
                "Give the last code a minute to arrive before asking for another.",
                code="too_soon",
                retry_at=recent[-1][0] + RESEND_AFTER,
            )
        otp = PhoneOtp.objects.create(
            phone_e164=phone,
            channel=channel,
            code_hash=_hash(phone, code),
            expires_at=now + CODE_TTL,
            requested_ip=ip,
        )

    # Sent after the row commits: a code that was sent always exists to be checked.
    try:
        otp_delivery.send(channel, phone, code)
    except otp_delivery.DeliveryFailed as exc:
        # The failed attempt does not count towards the hourly limit.
        PhoneOtp.objects.filter(pk=otp.pk).delete()
        others = [CHANNEL_NAMES[c] for c in channels if c != channel]
        hint = f", or ask for it by {others[0]}" if others else ""
        raise PhoneAuthError(
            f"We couldn't send the code on {CHANNEL_NAMES[channel]} just now. Try again{hint}.",
            code="delivery_failed",
        ) from exc

    return CodeSent(
        channel=channel, expires_at=otp.expires_at, resend_available_at=now + RESEND_AFTER, channels=channels
    )


def verify_code(
    raw_phone: str,
    code: str,
    *,
    accept_terms: bool = False,
    first_name: str = "",
    last_name: str = "",
) -> Verified:
    """Check a code; sign in the number's account, or create it."""
    phone = normalize(raw_phone)
    code = (code or "").strip()
    now = timezone.now()
    invalid = PhoneAuthError("That code isn't right or has expired. Ask for a new one.", code="invalid_code")

    # The outcome is decided inside the transaction and raised after it, so a
    # wrong guess is counted even though the request fails.
    outcome = None
    with transaction.atomic():
        _lock(phone)
        live = _live_codes(phone, now)
        matched = _matches(live, phone, code)
        existing = User.objects.filter(phone_e164=phone).first()
        if not matched:
            # A wrong guess costs every live code for the number, so sending
            # more codes never buys more guesses.
            live.update(wrong_attempts=F("wrong_attempts") + 1)
            outcome = invalid
        elif existing is None and not accept_terms:
            # The code is right, so the person owns the number: saying that an
            # account does not exist yet reveals nothing to them. The code
            # stays usable for the second request with the consent.
            outcome = PhoneAuthError(
                "Accept the terms and privacy policy to create your account.", code="terms_required"
            )
        else:
            # Every live code for the number is spent, not just the matching one.
            live.update(used_at=now)
    if outcome is not None:
        raise outcome

    if existing is not None:
        return Verified(user=_signed_in(existing, now), created=False)
    return _create(phone, now, first_name=first_name, last_name=last_name)


def _live_codes(phone: str, now):
    return PhoneOtp.objects.select_for_update().filter(
        phone_e164=phone, used_at__isnull=True, expires_at__gt=now, wrong_attempts__lt=MAX_WRONG_ATTEMPTS
    )


def _matches(live, phone: str, code: str) -> bool:
    expected = _hash(phone, code)
    return code.isdigit() and any(hmac.compare_digest(otp.code_hash, expected) for otp in live)


def add_to_account(user: User, raw_phone: str, code: str) -> User:
    """Check a code sent to ``raw_phone`` and make it the signed-in account's
    verified number: for accounts made with an email before phone sign-in, and
    for anyone changing their number. The code is asked for the usual way
    (:func:`request_code`).

    A number already on another account is refused, but only after a correct
    code: by then the person has shown the number is theirs."""
    phone = normalize(raw_phone)
    code = (code or "").strip()
    now = timezone.now()
    outcome: PhoneAuthError | None = None
    with transaction.atomic():
        _lock(phone)
        if not _spend(phone, code, now):
            outcome = _invalid_code()
        else:
            if User.objects.filter(phone_e164=phone).exclude(pk=user.pk).exists():
                outcome = _phone_taken()
            else:
                user.phone_e164 = phone
                user.phone_verified_at = now
                fields = ["phone_e164", "phone_verified_at"]
                if not user.phone:
                    user.phone = phone
                    fields.append("phone")
                try:
                    with transaction.atomic():
                        user.save(update_fields=fields)
                except IntegrityError:
                    # Another account took the number a moment ago.
                    outcome = _phone_taken()
    if outcome is not None:
        raise outcome
    return user


def confirm_number(raw_phone: str, code: str) -> str:
    """Check a code sent to ``raw_phone`` (asked for with :func:`request_code`)
    and spend it. Returns the number in E.164, or raises ``invalid_code``.

    For numbers that aren't a sign-in, such as the WhatsApp number in
    notification settings: proof the person can read messages on it."""
    phone = normalize(raw_phone)
    code = (code or "").strip()
    with transaction.atomic():
        _lock(phone)
        matched = _spend(phone, code, timezone.now())
    if not matched:
        raise _invalid_code()
    return phone


def _spend(phone: str, code: str, now) -> bool:
    """Inside a transaction holding the number's lock: spend every live code if
    ``code`` is one of them, otherwise count a wrong guess against them all."""
    live = _live_codes(phone, now)
    if not _matches(live, phone, code):
        live.update(wrong_attempts=F("wrong_attempts") + 1)
        return False
    live.update(used_at=now)
    return True


def _invalid_code() -> PhoneAuthError:
    return PhoneAuthError("That code isn't right or has expired. Ask for a new one.", code="invalid_code")


def _phone_taken() -> PhoneAuthError:
    return PhoneAuthError(
        "This number is already on another Nasuru account. Sign in with it, or use a different number.",
        code="phone_taken",
    )


def _signed_in(user: User, now) -> User:
    if not user.is_active:
        raise PhoneAuthError("This account is closed.", code="account_inactive")
    fields = ["last_login"]
    user.last_login = now
    if user.phone_verified_at is None:
        user.phone_verified_at = now
        fields.append("phone_verified_at")
    user.save(update_fields=fields)
    return user


def _create(phone: str, now, *, first_name: str, last_name: str) -> Verified:
    try:
        with transaction.atomic():
            user = User.objects.create_phone_user(
                phone,
                first_name=first_name.strip()[:100],
                last_name=last_name.strip()[:100],
                phone_verified_at=now,
                last_login=now,
                accepted_terms_at=now,
                accepted_terms_version=CURRENT_TERMS_VERSION,
                accepted_privacy_at=now,
                accepted_privacy_version=CURRENT_PRIVACY_VERSION,
            )
    except IntegrityError:
        # Another verification of this number created the account a moment
        # ago: this one signs in to it instead of creating a second.
        return Verified(user=_signed_in(User.objects.get(phone_e164=phone), now), created=False)
    return Verified(user=user, created=True)


def purge_old_codes(older_than: timedelta = timedelta(days=1)) -> int:
    deleted, _ = PhoneOtp.objects.filter(created_at__lt=timezone.now() - older_than).delete()
    return deleted
