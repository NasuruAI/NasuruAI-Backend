"""US-204: get alerts for new matching jobs (M2-7)."""

import uuid
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.jobs import alerts
from apps.jobs.models import Employer, Job, JobAlertSent, JobAlertSettings
from apps.jobs.normalize import normalize_title
from apps.notify.models import Category, Delivery

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"
# In the past, so every digest's "since" is before the real clock stamps jobs.
TODAY = timezone.localdate() - timedelta(days=5)
STRONG = "We need SQL, Python and Tableau every day."  # 3 of the candidate's skills


def make_job(title="Data Analyst", country="GB", description=STRONG, *, visible=True, seen_days_ago=0):
    employer, _ = Employer.objects.get_or_create(name="Acme", normalized_name="acme", country=country)
    seen = timezone.now() - timedelta(days=seen_days_ago)
    return Job.objects.create(
        canonical_key=uuid.uuid4().hex,
        employer=employer,
        title=title,
        normalized_title=normalize_title(title),
        country=country,
        location_text="London",
        description_text=description,
        first_seen_at=seen,
        last_seen_at=seen,
        visible=visible,
        trust_score=80 if visible else 30,
    )


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate, "work", {"title": "Data Analyst", "employer": "Bank", "skills": []}
    )
    for skill in ("SQL", "Python", "Tableau"):
        candidate_services.add_fact(candidate, "skill", {"name": skill})
    return candidate


def digests(candidate):
    return Delivery.objects.filter(recipient=candidate.user, category=Category.JOB_ALERT)


# --- What counts as a match ---------------------------------------------------


def test_a_strong_new_job_is_announced_in_one_digest(candidate):
    strong = make_job()
    assert alerts.digest(candidate, TODAY) == 1
    sent = JobAlertSent.objects.get()
    assert sent.job == strong and sent.fit_score >= JobAlertSettings.STRONG_FIT
    delivery = digests(candidate).get()
    assert delivery.dedupe_key == f"job-alert:{candidate.pk}:{TODAY.isoformat()}"
    assert "Data Analyst" in delivery.body and "Acme" in delivery.body


def test_weak_invisible_foreign_and_old_jobs_are_not_announced(candidate):
    make_job(title="Warehouse Operative", description="Lifting and packing.")  # weak fit
    make_job(visible=False)  # failed its trust checks
    make_job(country="DE")  # not the active destination
    make_job(seen_days_ago=30)  # before the first digest's look-back
    assert alerts.digest(candidate, TODAY) == 0
    assert not digests(candidate).exists()


def test_the_best_matches_come_first_and_the_digest_is_capped(candidate):
    JobAlertSettings.objects.create(candidate=candidate, max_jobs=2)
    for _ in range(4):
        make_job()
    assert alerts.digest(candidate, TODAY) == 2
    assert JobAlertSent.objects.count() == 2


# --- At most one digest a day ---------------------------------------------------


def test_a_second_pass_on_the_same_day_sends_nothing(candidate):
    make_job()
    alerts.digest(candidate, TODAY)
    make_job(title="Senior Data Analyst")
    assert alerts.digest(candidate, TODAY) == 0
    assert digests(candidate).values("dedupe_key").distinct().count() == 1


def test_a_retried_schedule_cannot_duplicate_the_digest(candidate):
    make_job()
    alerts.digest(candidate, TODAY)
    before = digests(candidate).count()
    # The ledger itself refuses a second row for the same key and channel.
    JobAlertSettings.objects.filter(candidate=candidate).update(last_digest_on=None)
    JobAlertSent.objects.all().delete()
    alerts.digest(candidate, TODAY)
    assert digests(candidate).count() == before


# --- Never the same job twice ----------------------------------------------------


def test_a_job_is_never_announced_twice(candidate):
    job = make_job()
    alerts.digest(candidate, TODAY)
    Job.objects.filter(pk=job.pk).update(checked_at=timezone.now())  # re-verified tomorrow
    assert alerts.digest(candidate, TODAY + timedelta(days=1)) == 0
    new = make_job()  # another strong one, posted since
    assert alerts.digest(candidate, TODAY + timedelta(days=2)) == 1
    assert set(JobAlertSent.objects.values_list("job_id", flat=True)) == {job.pk, new.pk}


def test_a_job_that_becomes_visible_later_is_still_new(candidate):
    job = make_job(visible=False, seen_days_ago=3)
    alerts.digest(candidate, TODAY)
    Job.objects.filter(pk=job.pk).update(visible=True, trust_score=80, checked_at=timezone.now())
    assert alerts.digest(candidate, TODAY + timedelta(days=1)) == 1


# --- Who gets one -----------------------------------------------------------------


def test_alerts_are_on_by_default_and_can_be_turned_off(candidate):
    make_job()
    JobAlertSettings.objects.create(candidate=candidate, enabled=False)
    assert alerts.digest(candidate, TODAY) == 0
    assert alerts.run_digests(TODAY) == {"digests": 0, "jobs": 0}


def test_no_destination_means_no_alerts(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    make_job()
    assert alerts.digest(candidate, TODAY) == 0


def test_the_daily_pass_reaches_every_candidate_and_survives_one_failure(candidate, django_user_model):
    make_job()
    other_user = django_user_model.objects.create_user("tunde@example.com", "pass-word-1234")
    other = candidate_services.get_or_create_candidate(other_user)
    candidate_services.choose_destination(other, "GB")
    real = alerts.digest

    def flaky(c, today):
        if c.pk == other.pk:
            raise RuntimeError("boom")
        return real(c, today)

    with mock.patch.object(alerts, "digest", flaky):
        assert alerts.run_digests(TODAY) == {"digests": 1, "jobs": 1}


def test_the_candidates_job_alert_preference_picks_the_channels(candidate):
    from apps.notifications.models import Channel, ChannelConfig
    from apps.notify import services as notify

    ChannelConfig.objects.create(
        channel=Channel.WHATSAPP, is_enabled=True, whatsapp_phone_number_id="123", access_token="token"
    )
    candidate.user.phone = "+2348031234567"
    candidate.user.save()
    profile = candidate.user.student_profile
    profile.whatsapp_opted_in_at = timezone.now()
    profile.save()
    notify.set_preference(candidate.user, Category.JOB_ALERT, "whatsapp", True)
    make_job()
    alerts.digest(candidate, TODAY)
    assert "whatsapp" in set(digests(candidate).values_list("channel", flat=True))


# --- API ----------------------------------------------------------------------------


def test_settings_api(ai_client, candidate):
    response = ai_client.get(f"{BASE}/me/job-alerts/")
    assert response.status_code == 200
    assert response.json() == {"enabled": True, "min_fit": 70, "max_jobs": 5, "last_digest_on": None}
    updated = ai_client.patch(f"{BASE}/me/job-alerts/", {"min_fit": 80, "enabled": False}, format="json")
    assert updated.status_code == 200
    assert updated.json()["min_fit"] == 80 and updated.json()["enabled"] is False
    assert ai_client.patch(f"{BASE}/me/job-alerts/", {"min_fit": 101}, format="json").status_code == 400
    assert (
        ai_client.patch(f"{BASE}/me/job-alerts/", {"last_digest_on": "2020-01-01"}, format="json").json()[
            "last_digest_on"
        ]
        is None
    )


def test_history_api(ai_client, candidate):
    make_job()
    alerts.digest(candidate, TODAY)
    rows = ai_client.get(f"{BASE}/me/job-alerts/sent/").json()
    assert len(rows) == 1 and rows[0]["title"] == "Data Analyst" and rows[0]["employer"] == "Acme"
