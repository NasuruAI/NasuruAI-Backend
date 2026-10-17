from decimal import Decimal

import pytest
from django.contrib.auth import get_user_model

from apps.accounts.models import StudentProfile
from apps.applications.models import Application
from apps.schools.models import (
    Country,
    Programme,
    RequirementCategory,
    RequirementItem,
    School,
    SchoolRequirementSet,
)

User = get_user_model()


@pytest.fixture(autouse=True)
def fast_password_hashing(settings):
    """Hash test passwords with MD5 instead of production PBKDF2.

    PBKDF2 at Django's default iteration count costs most of a second per user,
    and nearly every test creates at least one. That made the suite take over ten
    minutes. No test asserts on the hash itself; the login path still runs
    `check_password`, just against a cheaper hash.
    """
    settings.PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]


@pytest.fixture(autouse=True)
def email_off_the_network(settings):
    """Keep email on Django's test backend, never Zeptomail.

    ``send_email`` calls Zeptomail's HTTP API whenever ``ZEPTOMAIL_API_KEY`` is
    set, and a developer's ``.env`` has one. Clearing it in tests makes the
    provider fall back to Django's backend (locmem under the test runner), which
    ``mail.outbox`` captures — the same reason the LLM backend is forced to
    ``fake``. Without this, every email-delivery test would try a real network
    call and see an empty outbox.
    """
    settings.ZEPTOMAIL_API_KEY = ""


@pytest.fixture(autouse=True)
def isolated_cache(settings):
    """Give each test its own throttle counters.

    DRF throttling counts against the default cache. Sharing the dev Redis means
    one test's signups exhaust the 5/hour limit for every later test — and
    leaves that state behind for the next run.
    """
    from django.core.cache import cache

    settings.CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "test-cache",
        }
    }
    cache.clear()
    yield
    cache.clear()


@pytest.fixture(autouse=True)
def isolated_singletons():
    """Clear the cached singleton rows between tests.

    `Pricing.load()` and `BlogSettings.load()` cache, and a cache entry outlives
    a transaction rollback — so a test that raises the access fee would raise it
    for every test that ran afterwards, in a different file, with no visible
    connection.
    """
    from django.core.cache import cache

    keys = ("payments:pricing", "blog:settings")
    for key in keys:
        cache.delete(key)
    yield
    for key in keys:
        cache.delete(key)


@pytest.fixture
def access_fee():
    """The live access fee, for tests that need to quote it.

    A test must never hardcode the price: that is the bug this whole layer
    exists to remove, and a test that hardcodes it would start failing the moment
    somebody legitimately changed the fee.
    """
    from apps.payments.pricing import Pricing

    return Pricing.load()


@pytest.fixture(autouse=True)
def throttle_rates_follow_settings(monkeypatch):
    """Give every test the configured throttle rates.

    DRF copies the rates onto ``SimpleRateThrottle.THROTTLE_RATES`` once, when
    the module is first imported. If that import happened inside a test that
    had changed the rates, the changed rates stuck for the rest of the session,
    so rate-limit tests passed or failed depending on test order."""
    from rest_framework.settings import api_settings
    from rest_framework.throttling import SimpleRateThrottle

    monkeypatch.setattr(SimpleRateThrottle, "THROTTLE_RATES", dict(api_settings.DEFAULT_THROTTLE_RATES))


@pytest.fixture
def no_throttling(settings, monkeypatch):
    """For tests about something other than rate limiting."""
    from rest_framework.throttling import SimpleRateThrottle

    rates = dict.fromkeys(settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
    settings.REST_FRAMEWORK = {**settings.REST_FRAMEWORK, "DEFAULT_THROTTLE_RATES": rates}
    monkeypatch.setattr(SimpleRateThrottle, "THROTTLE_RATES", rates)
    return settings


@pytest.fixture(autouse=True)
def isolated_media(settings, tmp_path):
    """Keep uploaded test files out of the repo's media directory.

    Autouse: any test that uploads should get a throwaway location without
    having to remember to ask for one.
    """
    settings.MEDIA_ROOT = tmp_path / "media"
    settings.STORAGES = {
        **settings.STORAGES,
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        # Skip the manifest storage in tests — there is no collectstatic run.
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    }
    return settings.MEDIA_ROOT


@pytest.fixture
def student(db):
    user = User.objects.create_user(email="ada@example.com", password="pass-word-1234", first_name="Ada")
    return StudentProfile.objects.get(user=user)


@pytest.fixture
def other_student(db):
    user = User.objects.create_user(email="bola@example.com", password="pass-word-1234", first_name="Bola")
    return StudentProfile.objects.get(user=user)


@pytest.fixture
def staff(db):
    return User.objects.create_user(
        email="reviewer@nasuru.com", password="pass-word-1234", role=User.Role.REVIEWER, is_staff=True
    )


@pytest.fixture
def category(db):
    return RequirementCategory.objects.create(name="Documents & Transcripts", display_order=10)


@pytest.fixture
def school(db):
    country = Country.objects.create(name="Germany", iso_code="DE")
    return School.objects.create(name="HWR Berlin", country=country, city="Berlin")


@pytest.fixture
def programme(school):
    return Programme.objects.create(school=school, name="International Business Management")


@pytest.fixture
def requirement_set(school, programme, category):
    rset = SchoolRequirementSet.objects.create(school=school, programme=programme, name="Intake set")
    RequirementItem.objects.create(
        requirement_set=rset,
        category=category,
        label="Passport",
        is_required=True,
        is_shareable=True,
        shareable_key="passport",
        display_order=1,
    )
    RequirementItem.objects.create(
        requirement_set=rset,
        category=category,
        label="Transcript",
        is_required=True,
        display_order=2,
    )
    RequirementItem.objects.create(
        requirement_set=rset,
        category=category,
        label="Reference letter",
        is_required=False,
        display_order=3,
    )
    rset.publish()
    return rset


@pytest.fixture
def application(student, school, programme, requirement_set):
    return Application.objects.create(
        student=student, school=school, programme=programme, intake="October 2027"
    )


@pytest.fixture
def gateway_config(db, settings):
    from apps.payments.models import Gateway, PaymentGatewayConfig

    return PaymentGatewayConfig.objects.create(
        gateway=Gateway.PAYSTACK,
        currency="NGN",
        is_active=True,
        is_test_mode=True,
        public_key="pk_test_123",
        secret_key="sk_test_secret",
        webhook_secret="sk_test_secret",
    )


@pytest.fixture
def access_fee_payment(student, gateway_config):
    from apps.payments.models import Payment

    return Payment.objects.create(
        reference=Payment.generate_reference(),
        gateway=gateway_config.gateway,
        gateway_config=gateway_config,
        student=student,
        email=student.user.email,
        purpose=Payment.Purpose.ACCESS_FEE,
        amount=Decimal("5000.00"),
        currency="NGN",
    )


@pytest.fixture
def api():
    from rest_framework.test import APIClient

    return APIClient()


@pytest.fixture
def as_student(api, student):
    api.force_authenticate(user=student.user)
    return api


@pytest.fixture
def paid_student(student):
    """A student who has actually paid — most of the platform is behind this."""
    student.has_platform_access = True
    student.stage = student.Stage.PAID
    student.save()
    return student


@pytest.fixture
def as_paid_student(api, paid_student):
    api.force_authenticate(user=paid_student.user)
    return api


@pytest.fixture
def reviewer(db):
    """Staff who may review documents and nothing else."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    return User.objects.create_user(
        email="doc.reviewer@nasuru.com",
        password="pass-word-1234",
        role=User.Role.REVIEWER,
        is_staff=True,
    )


@pytest.fixture
def as_reviewer(api, reviewer):
    api.force_authenticate(user=reviewer)
    return api


@pytest.fixture
def superadmin(db):
    from django.contrib.auth import get_user_model

    User = get_user_model()
    return User.objects.create_superuser(email="boss@nasuru.com", password="pass-word-1234")


@pytest.fixture
def as_admin(api, superadmin):
    api.force_authenticate(user=superadmin)
    return api
