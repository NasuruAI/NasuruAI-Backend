"""Five senders racing on one ledger row send one email; two schedulers racing
insert one row per channel."""

import pytest
from django.contrib.auth import get_user_model
from django.core import mail

from apps.accounts.models import StudentProfile
from apps.notify import services
from apps.notify.models import Delivery

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def user():
    user = get_user_model().objects.create_user(email="n@example.com", password="pass-word-1234")
    StudentProfile.objects.get_or_create(user=user)
    return user


def test_racing_senders_deliver_once(run_concurrently, user):
    services.schedule(user, key="k", category="deadline", body="Closes soon.")
    email = Delivery.objects.get(channel="email")
    results, errors = run_concurrently(lambda i: services.send(email.pk), 5)
    assert errors == [None] * 5
    assert sorted(results).count("sent") == 1
    assert len(mail.outbox) == 1


def test_racing_schedulers_insert_one_row_per_channel(run_concurrently, user):
    _, errors = run_concurrently(lambda i: services.schedule(user, key="k", category="deadline", body="x"), 4)
    assert errors == [None] * 4
    assert Delivery.objects.count() == 2
