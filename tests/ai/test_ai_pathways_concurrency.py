"""Plan races: double taps on share, two devices on one to-do."""

from collections import Counter

import pytest
from django.db import transaction

from apps.candidates import services as candidate_services
from apps.pathways import services
from apps.pathways.models import ShareLink, Todo

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


def test_racing_share_taps_leave_one_live_link(candidate, run_concurrently):
    results, errors = run_concurrently(lambda i: services.create_share_link(candidate).pk, 6)
    assert errors == [None] * 6
    assert ShareLink.objects.filter(candidate=candidate, revoked_at__isnull=True).count() == 1


def test_two_devices_ticking_one_todo_tick_it_once(candidate, run_concurrently):
    todo = Todo.objects.create(candidate=candidate, key="gb:x", title="Do it")

    def tick(i):
        try:
            with transaction.atomic():
                services.set_todo(candidate, todo.pk, todo.version, True, confirmed_via="self")
            return "ok"
        except services.TodoConflict:
            return "conflict"

    results, errors = run_concurrently(tick, 5)
    assert errors == [None] * 5
    assert Counter(results) == {"ok": 1, "conflict": 4}
