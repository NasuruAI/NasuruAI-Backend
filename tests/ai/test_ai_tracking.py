"""apps.tracking — the board's state machine, version checks, suggestions,
and the follow-up and deadline reminders it schedules (M5-4, M5-5, M4-6)."""

from datetime import date, timedelta

import pytest
from django.utils import timezone
from jobs_support import make_feed, make_posting, settle
from rest_framework.test import APIClient

from apps.accounts.models import StudentProfile
from apps.answerpacks import services as pack_services
from apps.answerpacks.models import AnswerPack
from apps.candidates import services as candidate_services
from apps.catalogue.models import Institution, Intake, Programme
from apps.jobs import services as job_services
from apps.jobs.models import Job
from apps.notify.models import Delivery
from apps.sources.models import Source
from apps.tracking import services
from apps.tracking.models import Application, Suggestion

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1/me/applications/"
DEADLINES = "/api/ai/v1/me/deadlines/"


@pytest.fixture
def candidate(ai_user):
    StudentProfile.objects.get_or_create(user=ai_user)
    return candidate_services.get_or_create_candidate(ai_user)


@pytest.fixture
def job():
    job_services.process_postings([make_posting(make_feed()).pk])
    settle()
    return Job.objects.get()


@pytest.fixture
def intake(db):
    source = Source.objects.create(name="Uni", url="https://uni.example/")
    uni = Institution.objects.create(
        name="Example University", normalized_name="example university", country="GB", source=source
    )
    programme = Programme.objects.create(
        institution=uni, name="MSc Data Science", level="master", duration_months=12, source=source
    )
    today = timezone.localdate()
    return Intake.objects.create(
        programme=programme, starts_on=today + timedelta(days=200), deadline=today + timedelta(days=45)
    )


def card_for_job(client, job):
    return client.post(BASE, {"job": str(job.pk)}, format="json").data


def move(client, card, to, **extra):
    return client.post(
        f"{BASE}{card['id']}/move/", {"to": to, "version": card["version"], **extra}, format="json"
    )


def keys(prefix=""):
    return sorted(
        set(
            Delivery.objects.filter(dedupe_key__startswith=prefix)
            .exclude(state="suppressed")
            .values_list("dedupe_key", flat=True)
        )
    )


# --- The state machine ------------------------------------------------------------------------


def test_cards_move_only_along_the_allowed_path(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    assert (card["state"], card["version"]) == ("saved", 1)
    assert [s["state"] for s in card["next_states"]] == ["pack_ready", "applied", "withdrawn"]
    jump = move(ai_client, card, "offer")
    assert jump.status_code == 400 and jump.data["code"] == "invalid_move"
    applied = move(ai_client, card, "applied")
    assert applied.status_code == 200 and applied.data["version"] == 2 and applied.data["applied_at"]
    events = ai_client.get(f"{BASE}{card['id']}/").data["events"]
    assert [(e["from_state"], e["to_state"]) for e in events] == [("", "saved"), ("saved", "applied")]


def test_a_stale_version_is_a_conflict_with_the_current_card(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    move(ai_client, card, "applied")
    stale = move(ai_client, card, "withdrawn")  # still holding version 1
    assert (
        stale.status_code == 409
        and stale.data["current"]["state"] == "applied"
        and stale.data["current"]["version"] == 2
    )


def test_a_visa_decision_needs_its_outcome(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    for state in ("applied", "offer", "visa_filed"):
        card = move(ai_client, card, state).data
    assert move(ai_client, card, "visa_decided").status_code == 400
    decided = move(ai_client, card, "visa_decided", visa_outcome="granted")
    assert decided.data["visa_outcome"] == "granted"


def test_one_card_per_job_and_archiving(ai_client, candidate, job):
    first = ai_client.post(BASE, {"job": str(job.pk)}, format="json")
    again = ai_client.post(BASE, {"job": str(job.pk)}, format="json")
    assert (first.status_code, again.status_code, first.data["id"]) == (201, 200, again.data["id"])
    board = ai_client.get(BASE).data["columns"]
    assert [len(c["cards"]) for c in board if c["state"] == "saved"] == [1]
    assert ai_client.delete(f"{BASE}{first.data['id']}/").status_code == 204
    assert (
        ai_client.post(BASE, {"job": str(job.pk)}, format="json").status_code == 201
    )  # a fresh card after archiving


def test_cards_are_private(ai_client, candidate, job, django_user_model):
    card = card_for_job(ai_client, job)
    other = APIClient()
    other.force_authenticate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    assert other.get(f"{BASE}{card['id']}/").status_code == 404
    assert move(other, card, "applied").status_code == 404


# --- Suggestions (US-503) ---------------------------------------------------------------------


def test_my_move_wins_over_a_suggestion_which_shows_as_outdated(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    app = Application.objects.get(pk=card["id"])
    suggestion = services.suggest(
        app, "applied", source="email", summary="Application received email from Acme"
    )
    move(ai_client, card, "withdrawn")
    suggestion.refresh_from_db()
    assert suggestion.status == "outdated"
    response = ai_client.post(f"{BASE}{card['id']}/suggestions/{suggestion.pk}/accept/")
    assert response.status_code == 404  # nothing pending to accept


def test_accepting_a_current_suggestion_moves_the_card(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    app = Application.objects.get(pk=card["id"])
    suggestion = services.suggest(app, "applied", source="email", summary="Application received")
    moved = ai_client.post(f"{BASE}{card['id']}/suggestions/{suggestion.pk}/accept/")
    assert moved.status_code == 200 and moved.data["state"] == "applied"
    assert Suggestion.objects.get(pk=suggestion.pk).status == "accepted"
    detail = ai_client.get(f"{BASE}{card['id']}/").data
    assert detail["events"][-1]["actor"] == "suggestion"


def test_a_finished_answer_pack_moves_a_saved_card_but_never_overrides_me(
    candidate, job, django_capture_on_commit_callbacks
):
    app, _ = services.create_card(candidate, job=job)
    pack = AnswerPack.objects.create(candidate=candidate, job=job, profile_version=0, status="answering")
    with django_capture_on_commit_callbacks(execute=True):
        pack_services.finish_pack(pack.pk)
    app.refresh_from_db()
    assert (app.state, app.version) == ("pack_ready", 2)

    services.move(candidate, app.pk, "applied", app.version)
    with django_capture_on_commit_callbacks(execute=True):
        pack_services.finish_pack(pack.pk)
    assert Application.objects.get(pk=app.pk).state == "applied"


# --- Reminders --------------------------------------------------------------------------------


def test_working_days_skip_weekends():
    friday = date(2026, 9, 25)
    assert services.add_working_days(friday, 1) == date(2026, 9, 28)
    assert services.add_working_days(friday, 10) == date(2026, 10, 9)


def test_applying_schedules_a_follow_up_that_moving_on_cancels(ai_client, candidate, job):
    card = card_for_job(ai_client, job)
    applied = move(ai_client, card, "applied").data
    follow_up = Delivery.objects.filter(dedupe_key__startswith=f"followup:{card['id']}:").first()
    applied_on = timezone.localtime(Application.objects.get(pk=card["id"]).applied_at).date()
    assert timezone.localtime(follow_up.not_before).date() == services.add_working_days(applied_on, 10)
    assert timezone.localtime(follow_up.not_before).hour == 9
    move(ai_client, applied, "interview")
    assert keys(f"followup:{card['id']}:") == []


def test_deadline_reminders_at_60_30_and_7_days_skip_the_past(candidate, intake):
    app, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    # 45 days out: the 60-day reminder's moment has passed.
    assert keys(f"deadline:{app.pk}:") == [
        f"deadline:{app.pk}:{intake.pk}:{intake.deadline}:d30",
        f"deadline:{app.pk}:{intake.pk}:{intake.deadline}:d7",
    ]


def test_applying_stops_deadline_reminders(candidate, intake):
    app, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    services.move(candidate, app.pk, "applied", 1)
    assert keys(f"deadline:{app.pk}:") == []


def test_a_moved_deadline_reschedules_and_never_repeats_a_sent_reminder(
    candidate, intake, researcher_client, django_capture_on_commit_callbacks
):
    app, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    old = intake.deadline
    Delivery.objects.filter(dedupe_key__endswith=":d30").update(state="sent", sent_at=timezone.now())
    new = old + timedelta(days=14)
    with django_capture_on_commit_callbacks(execute=True):
        response = researcher_client.patch(
            f"/api/ai/v1/staff/intakes/{intake.pk}/", {"deadline": new.isoformat()}, format="json"
        )
    assert response.status_code == 200
    live = keys(f"deadline:{app.pk}:")
    assert f"deadline:{app.pk}:{intake.pk}:{old}:d30" in live  # already sent: kept, not repeated
    assert f"deadline:{app.pk}:{intake.pk}:{old}:d7" not in live  # unsent: suppressed
    assert (
        f"deadline:{app.pk}:{intake.pk}:{new}:d30" in live
        and f"deadline:{app.pk}:{intake.pk}:{new}:d7" in live
    )
    assert Delivery.objects.filter(
        dedupe_key=f"deadline:{app.pk}:{intake.pk}:{old}:d7", state="suppressed"
    ).exists()


def test_archiving_silences_the_card(candidate, intake):
    app, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    services.archive(candidate, app.pk)
    assert keys(f"deadline:{app.pk}:") == []


# --- My deadlines (web.md §10.4) --------------------------------------------------------------


def test_my_deadlines_lists_soonest_first_and_skips_undated_or_archived(ai_client, candidate, intake, job):
    with_deadline, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    undated, _ = services.create_card(candidate, job=job)  # no intake: never a deadline
    intake2 = Intake.objects.create(
        programme=intake.programme,
        starts_on=intake.starts_on + timedelta(days=100),
        deadline=intake.deadline - timedelta(days=10),
    )
    archived, _ = services.create_card(candidate, programme=intake.programme, intake=intake2)
    services.archive(candidate, archived.pk)

    rows = ai_client.get(DEADLINES).data["results"]
    assert [str(r["id"]) for r in rows] == [str(with_deadline.pk)]
    assert rows[0]["type"] == "application"
    assert rows[0]["date"] == intake.deadline
    assert rows[0]["title"] == with_deadline.title

    filtered = ai_client.get(DEADLINES, {"type": "scholarship"}).data["results"]
    assert filtered == []
    assert undated.title  # sanity: the fixture card exists, just has no deadline to show


def test_my_deadlines_ics_is_a_valid_calendar_feed(ai_client, candidate, intake):
    app, _ = services.create_card(candidate, programme=intake.programme, intake=intake)
    response = ai_client.get(f"{DEADLINES}ics/")
    assert response.status_code == 200
    assert response["Content-Type"] == "text/calendar"
    body = response.content.decode("utf-8")
    assert body.startswith("BEGIN:VCALENDAR\r\n") and body.rstrip("\r\n").endswith("END:VCALENDAR")
    assert f"UID:deadline-{app.pk}@nasuru.ai" in body
    assert f"DTSTART;VALUE=DATE:{intake.deadline:%Y%m%d}" in body
