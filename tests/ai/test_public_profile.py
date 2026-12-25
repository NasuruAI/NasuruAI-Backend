"""The shareable profile: off until turned on, confirmed facts only, CV fields
only, contact details hidden unless chosen, and a link that can be replaced."""

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.candidates.models import CandidateOccupation, ProfileFact

pytestmark = pytest.mark.django_db

SETTINGS = "/api/ai/v1/me/public-profile/"
PUBLIC = "/api/ai/v1/profiles/{slug}/"


@pytest.fixture
def candidate(ai_user):
    ai_user.first_name, ai_user.last_name = "Ada", "Obi"
    ai_user.save(update_fields=["first_name", "last_name"])
    candidate = candidate_services.get_or_create_candidate(ai_user)

    def fact(kind, data, status=ProfileFact.Status.CONFIRMED):
        return ProfileFact.objects.create(
            candidate=candidate,
            kind=kind,
            data=data,
            status=status,
            origin=ProfileFact.Origin.EXTRACTED,
            source_excerpt="private text from a payslip",
            confirmed_at=timezone.now() if status == ProfileFact.Status.CONFIRMED else None,
        )

    fact(
        "work",
        {
            "title": "Nurse",
            "employer": "LUTH",
            "start": "2019-01",
            "end": "2021-02",
            "duties": ["Ward care"],
            "salary": "N200,000",
        },
    )
    fact("work", {"title": "Charge nurse", "employer": "Reddington", "start": "2021-03", "current": True})
    fact("education", {"qualification": "BSc Nursing", "institution": "UNILAG", "end": "2018-07"})
    fact("skill", {"name": "Patient care"})
    fact("skill", {"name": "Unchecked skill"}, status=ProfileFact.Status.UNCONFIRMED)
    fact("test_score", {"test": "IELTS", "overall": "7.5"})
    return candidate


def public(slug):
    return APIClient().get(PUBLIC.format(slug=slug))


def test_it_is_off_until_turned_on(ai_client, candidate):
    state = ai_client.get(SETTINGS).json()
    assert state["enabled"] is False
    assert state["slug"].startswith("ada-obi-") and state["url"].endswith(f"/ai/u/{state['slug']}")
    assert public(state["slug"]).status_code == 404

    ai_client.patch(SETTINGS, {"enabled": True}, format="json")
    assert public(state["slug"]).status_code == 200


def test_the_page_shows_confirmed_cv_fields_only(ai_client, candidate):
    slug = ai_client.patch(SETTINGS, {"enabled": True}, format="json").json()["slug"]
    page = public(slug).json()

    assert page["name"] == "Ada Obi"
    work = page["sections"]["work"]
    # Current role first, then newest first.
    assert [role["title"] for role in work] == ["Charge nurse", "Nurse"]
    assert "salary" not in work[1]  # not a CV field
    assert work[1]["duties"] == ["Ward care"]
    assert [skill["name"] for skill in page["sections"]["skill"]] == ["Patient care"]  # confirmed only
    # Test scores are left out unless chosen.
    assert "test_score" not in page["sections"]
    assert "private text" not in str(page)


def test_contact_details_are_hidden_unless_chosen(ai_client, ai_user, candidate):
    ai_user.phone_e164, ai_user.phone_verified_at = "+2348031234567", timezone.now()
    ai_user.save(update_fields=["phone_e164", "phone_verified_at"])
    slug = ai_client.patch(SETTINGS, {"enabled": True}, format="json").json()["slug"]
    page = public(slug).json()
    assert page["email"] == "" and page["phone"] == ""

    ai_client.patch(SETTINGS, {"show_email": True, "show_phone": True}, format="json")
    page = public(slug).json()
    assert page["email"] == ai_user.email and page["phone"] == "+2348031234567"


def test_an_unverified_phone_is_never_shown(ai_client, ai_user, candidate):
    ai_user.phone_e164 = "+2348031234567"
    ai_user.save(update_fields=["phone_e164"])
    slug = ai_client.patch(SETTINGS, {"enabled": True, "show_phone": True}, format="json").json()["slug"]
    assert public(slug).json()["phone"] == ""


def test_headline_about_and_sections_are_the_candidates_choice(ai_client, candidate):
    CandidateOccupation.objects.create(
        candidate=candidate, system="isco08", code="2221", title="Nursing professional"
    )
    state = ai_client.get(SETTINGS).json()
    assert state["suggested_headline"] == "Nursing professional"

    slug = state["slug"]
    ai_client.patch(SETTINGS, {"enabled": True}, format="json")
    assert public(slug).json()["headline"] == "Nursing professional"  # the occupation until they write one

    state = ai_client.patch(
        SETTINGS,
        {
            "headline": "ICU nurse moving to Germany",
            "about": "Eight years on busy wards.",
            "sections": ["test_score", "work"],
        },
        format="json",
    ).json()
    assert state["sections"] == ["work", "test_score"]  # kept in the CV's order
    page = public(slug).json()
    assert page["headline"] == "ICU nurse moving to Germany" and page["about"] == "Eight years on busy wards."
    assert set(page["sections"]) == {"work", "test_score"}
    assert page["sections"]["test_score"] == [{"test": "IELTS", "overall": "7.5"}]


def test_a_new_link_cuts_off_the_old_one(ai_client, candidate):
    old = ai_client.patch(SETTINGS, {"enabled": True}, format="json").json()["slug"]
    new = ai_client.post(f"{SETTINGS}new-link/").json()["slug"]
    assert new != old and new.startswith("ada-obi-")
    assert public(old).status_code == 404
    assert public(new).status_code == 200


def test_views_are_counted(ai_client, candidate):
    slug = ai_client.patch(SETTINGS, {"enabled": True}, format="json").json()["slug"]
    public(slug)
    public(slug)
    assert ai_client.get(SETTINGS).json()["view_count"] == 2


def test_turning_it_off_hides_the_page(ai_client, candidate):
    slug = ai_client.patch(SETTINGS, {"enabled": True}, format="json").json()["slug"]
    ai_client.patch(SETTINGS, {"enabled": False}, format="json")
    assert public(slug).status_code == 404


def test_unknown_sections_are_refused(ai_client, candidate):
    response = ai_client.patch(SETTINGS, {"sections": ["passport"]}, format="json")
    assert response.status_code == 400
