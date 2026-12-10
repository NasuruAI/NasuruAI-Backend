"""apps.gamification — the journey: quests derived from real state, XP that is
awarded once and never un-earned, and the B2 hero quest."""

import pytest
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.gamification import services
from apps.gamification.models import CandidateAchievement

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


def quest(state, code):
    return next(q for q in state["quests"] if q["code"] == code)


def test_a_fresh_candidate_starts_at_zero(candidate):
    state = services.state(candidate)
    assert state["xp"] == 0
    assert state["level"] == 1 and state["level_name"] == "Explorer"
    assert state["badges"] == []
    assert quest(state, "profile")["status"] == "active"
    # The B2 quest is gated behind B1, so it reads as locked at the start.
    assert quest(state, "german_b2")["status"] == "locked"


def test_completing_milestones_awards_xp_and_badges(candidate):
    candidate.onboarding_completed_at = timezone.now()
    candidate.save(update_fields=["onboarding_completed_at"])
    # A confirmed German B2 fact clears both the B1 and B2 quests at once.
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "B2"})

    state = services.state(candidate)

    assert quest(state, "profile")["status"] == "done"
    assert quest(state, "german_b1")["status"] == "done"
    assert quest(state, "german_b2")["status"] == "done"
    assert state["xp"] == 100 + 150 + 300
    titles = {b["title"] for b in state["badges"]}
    assert {"Explorer", "Sprachstarter", "B2 Champion"} <= titles
    assert "german_b2" in state["new_badges"]  # celebrated once, on first read


def test_xp_is_awarded_once_and_never_un_earned(candidate):
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "B2"})
    first = services.state(candidate)
    assert "german_b2" in first["new_badges"]

    second = services.state(candidate)
    assert second["xp"] == first["xp"]  # idempotent
    assert second["new_badges"] == []  # already celebrated
    assert CandidateAchievement.objects.filter(candidate=candidate, quest_code="german_b2").count() == 1

    # Reject the language fact: the badge and its XP are durable, not revoked.
    candidate.facts.update(status="rejected")
    third = services.state(candidate)
    assert third["xp"] == first["xp"]
    assert {"german_b2"} <= {b["code"] for b in third["badges"]}


def test_ready_needs_every_other_quest(candidate):
    candidate.onboarding_completed_at = timezone.now()
    candidate.save(update_fields=["onboarding_completed_at"])
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "B2"})

    # Missing plan, documents and a training place: not ready yet.
    assert quest(services.state(candidate), "ready")["status"] == "locked"


def test_the_journey_api_awards_and_acknowledges(ai_client, candidate):
    candidate.onboarding_completed_at = timezone.now()
    candidate.save(update_fields=["onboarding_completed_at"])

    body = ai_client.get(f"{BASE}/me/journey/").json()
    assert body["xp"] == 100
    assert "profile" in body["new_badges"]

    seen = ai_client.post(f"{BASE}/me/journey/seen/")
    assert seen.status_code == 200 and seen.json()["cleared"] >= 1
    assert CandidateAchievement.objects.filter(candidate=candidate, seen=False).count() == 0
