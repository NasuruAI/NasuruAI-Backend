"""apps.rules.points — CRS, Opportunity Card and UK Skilled Worker calculators.

Reference totals are worked out by hand from the seeded tables (the arithmetic
is in each test), so a regression in the calculator shows up as a wrong number.
Comparing against the official IRCC calculator is a researcher task (see
docs/nasuru-ai/build-checklist.md).
"""

from datetime import date

import pytest
from django.core.management import call_command
from rest_framework.test import APIClient

from apps.candidates import services as candidate_services
from apps.rules import points
from apps.rules.points_tables import CA_CRS
from apps.sources.models import Fact, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"
CLB = points.ABILITIES


@pytest.fixture
def seeded(db):
    call_command("seed_points")
    call_command("seed_rules")


def clb(level):
    return dict.fromkeys(CLB, level)


def crs(**inputs):
    return points.calculate(points.Scheme.CA_CRS, points.validate_inputs(points.Scheme.CA_CRS, inputs))


# --- CRS reference profiles ------------------------------------------------------------


def test_crs_single_master_clb9_three_years_abroad(seeded):
    # age 29: 110; master's: 135; CLB 9 x4: 31x4 = 124; Canadian work: 0;
    # transferability: education+language 50, foreign work+language 50 → 100. Total 469.
    result = crs(age=29, education="master", first_language_clb=clb(9), foreign_work_years=3)
    assert result.total == 469
    assert {line.factor: line.points for line in result.lines}["Skill transferability"] == 100


def test_crs_single_bachelor_clb7_two_years_abroad(seeded):
    # age 33: 88; bachelor's: 120; CLB 7 x4: 17x4 = 68; transferability 13 + 13 = 26. Total 302.
    assert crs(age=33, education="bachelor", first_language_clb=clb(7), foreign_work_years=2).total == 302


def test_crs_with_spouse_doctorate_clb10_and_canadian_work(seeded):
    # spouse tables: age 35: 70; doctorate: 140; CLB 10 x4: 32x4 = 128; 1 year Canadian: 35;
    # spouse factors 0; transferability: education min(50, 50+25)=50, foreign min(50, 50+25)=50 → 100.
    # Total 473.
    result = crs(
        age=35,
        with_spouse=True,
        education="doctorate",
        first_language_clb=clb(10),
        canadian_work_years=1,
        foreign_work_years=3,
    )
    assert result.total == 473


def test_crs_additional_points(seeded):
    base = crs(age=29, education="master", first_language_clb=clb(9), foreign_work_years=3).total
    assert (
        crs(
            age=29,
            education="master",
            first_language_clb=clb(9),
            foreign_work_years=3,
            provincial_nomination=True,
        ).total
        == base + 600
    )
    assert (
        crs(
            age=29,
            education="master",
            first_language_clb=clb(9),
            foreign_work_years=3,
            canadian_study="3_plus",
            sibling=True,
        ).total
        == base + 30 + 15
    )
    assert (
        crs(
            age=29,
            education="master",
            first_language_clb=clb(9),
            foreign_work_years=3,
            second_language_nclc=clb(7),
        ).total
        == base + 12 + 50
    )  # French: 3x4 core + 50 bonus


def test_crs_edges_score_zero_not_crash(seeded):
    assert crs().total == 0
    assert crs(age=50).total == 0
    assert crs(age=17).total == 0


def test_ielts_converts_to_clb_per_ability():
    table = CA_CRS["ielts_to_clb"]
    assert points.ielts_to_clb(
        {"listening": 8.0, "reading": 7.0, "writing": 6.5, "speaking": 5.5}, table
    ) == {
        "listening": 9,
        "reading": 9,
        "writing": 8,
        "speaking": 6,
    }
    assert points.ielts_to_clb(
        {"listening": 8.5, "reading": 8.0, "writing": 7.5, "speaking": 7.5}, table
    ) == clb(10)
    assert points.ielts_to_clb({"listening": 3.0}, table)["listening"] == 0


def test_what_ifs_are_ranked_by_gain_and_only_list_improvements(seeded):
    result = crs(age=29, education="bachelor", first_language_clb=clb(7), foreign_work_years=1)
    gains = [w.gain for w in result.what_ifs]
    assert gains == sorted(gains, reverse=True)
    assert result.what_ifs[0].change == "A provincial nomination"
    assert all(w.gain > 0 for w in result.what_ifs)
    assert not any(w.change.startswith("A master") for w in crs(age=29, education="master").what_ifs)


def test_unknown_or_out_of_range_inputs_are_refused():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        points.validate_inputs(points.Scheme.CA_CRS, {"age": 29, "bribe": 600})
    with pytest.raises(ValidationError):
        points.validate_inputs(
            points.Scheme.CA_CRS,
            {"first_language_clb": {"listening": 15, "reading": 1, "writing": 1, "speaking": 1}},
        )


def test_seeded_tables_are_unverified(seeded):
    assert crs(age=29).is_stale is True


# --- From a real profile ----------------------------------------------------------------------


@pytest.fixture
def candidate(ai_user):
    return candidate_services.get_or_create_candidate(ai_user)


def test_crs_inputs_are_read_from_the_confirmed_profile(seeded, candidate):
    candidate_services.save_questionnaire(
        candidate, {"date_of_birth": date(1997, 1, 1), "marital_status": "single"}
    )
    candidate_services.add_fact(
        candidate, "education", {"qualification": "B.Sc.", "level": "bachelor", "institution": "UNILAG"}
    )
    candidate_services.add_fact(
        candidate, "education", {"qualification": "M.Sc.", "level": "master", "institution": "UI"}
    )
    candidate_services.add_fact(
        candidate,
        "test_score",
        {
            "test": "IELTS",
            "overall": "7.5",
            "components": [
                {"name": "Listening", "score": "8.0"},
                {"name": "Reading", "score": "7.0"},
                {"name": "Writing", "score": "7.0"},
                {"name": "Speaking", "score": "7.0"},
            ],
        },
    )
    candidate_services.add_fact(
        candidate,
        "work",
        {"title": "Analyst", "employer": "X", "country": "NG", "start": "2020-01", "current": True},
    )
    result = points.for_profile(
        points.Scheme.CA_CRS, candidate_services.confirmed_profile(candidate), on=date(2026, 9, 23)
    )
    assert result.inputs["education"] == "master"
    assert result.inputs["first_language_clb"] == clb(9)
    assert result.inputs["foreign_work_years"] == 6
    assert any("Educational Credential Assessment" in a for a in result.assumptions)
    assert len(result.assumptions) == len(set(result.assumptions))


def test_only_an_overall_band_is_assumed_for_every_ability(seeded, candidate):
    candidate_services.add_fact(candidate, "test_score", {"test": "IELTS", "overall": "7.0"})
    result = points.for_profile(points.Scheme.CA_CRS, candidate_services.confirmed_profile(candidate))
    # IELTS 7.0: listening needs 7.5 for CLB 8, so it is CLB 7; the others reach CLB 9 at 7.0.
    assert result.inputs["first_language_clb"] == {"listening": 7, "reading": 9, "writing": 9, "speaking": 9}
    assert any("overall IELTS band" in a for a in result.assumptions)


def test_a_what_if_changes_inputs_without_touching_the_profile(seeded, candidate):
    profile = candidate_services.confirmed_profile(candidate)
    base = points.for_profile(points.Scheme.CA_CRS, profile)
    tried = points.for_profile(points.Scheme.CA_CRS, profile, {"provincial_nomination": True})
    assert tried.total == base.total + 600
    assert "what-if" in tried.assumptions[-1]
    assert candidate_services.confirmed_profile(candidate) == profile


# --- Germany Opportunity Card ------------------------------------------------------------------


def opportunity(**inputs):
    scheme = points.Scheme.DE_OPPORTUNITY_CARD
    return points.calculate(scheme, points.validate_inputs(scheme, inputs))


def test_opportunity_card_needs_six_points_and_the_prerequisites(seeded):
    # German A2: 1; age 29: 2; 2+ years in the last 5: 2 → 5, one short.
    short = opportunity(qualification="degree", german="A2", english="B2", age=29, years_last_five=3)
    assert (short.total, short.threshold, short.meets_threshold) == (5, 6, False)
    assert short.what_ifs[0].change == "Partial recognition of your qualification"
    assert short.what_ifs[0].total == 9

    enough = opportunity(qualification="degree", german="B1", english="B2", age=29, years_last_five=3)
    assert (enough.total, enough.meets_threshold) == (6, True)


def test_points_without_the_prerequisites_do_not_qualify(seeded):
    result = opportunity(german="C1", age=29, years_last_seven=6, recognition="partial")
    assert result.total >= 6
    assert result.meets_threshold is False
    assert any("Required first" in a for a in result.assumptions)


# --- UK Skilled Worker ---------------------------------------------------------------------------


def uk(**inputs):
    scheme = points.Scheme.GB_SKILLED_WORKER
    return points.calculate(scheme, points.validate_inputs(scheme, inputs))


def test_uk_points_read_the_salary_thresholds_from_the_rules(seeded):
    offer = {"sponsored_offer": True, "skill_level_ok": True, "english_b2": True}
    assert uk(**offer, salary=45000, age=30).total == 70
    assert uk(**offer, salary=34000, age=24).total == 70  # new-entrant rate
    assert uk(**offer, salary=34000, age=30).total == 50
    assert uk(**offer, salary=34000, age=30).meets_threshold is False


# --- API ----------------------------------------------------------------------------------------


def test_the_candidate_calculator_and_what_ifs(ai_client, candidate, seeded):
    body = ai_client.get(f"{BASE}/me/points/ca_crs/").json()
    assert body["scheme"] == "ca_crs"
    assert body["is_stale"] is True
    assert body["reference"] is None
    tried = ai_client.post(
        f"{BASE}/me/points/ca_crs/", {"overrides": {"provincial_nomination": True}}, format="json"
    )
    assert tried.json()["total"] == body["total"] + 600
    bad = ai_client.post(f"{BASE}/me/points/ca_crs/", {"overrides": {"bribe": 1}}, format="json")
    assert (bad.status_code, bad.json()["code"]) == (400, "invalid_inputs")
    assert ai_client.get(f"{BASE}/me/points/au_skillselect/").status_code == 404


def test_the_latest_draw_is_shown_only_when_a_researcher_recorded_it(ai_client, candidate, seeded):
    source = Source.objects.get(url__contains="express-entry.html")
    Fact.objects.create(
        source=source, key="ca.express_entry.latest_cutoff", label="Latest general draw", value=489
    )
    body = ai_client.get(f"{BASE}/me/points/ca_crs/").json()
    assert body["reference"]["value"] == 489
    assert body["reference"]["source_url"] == source.url


def test_the_public_tool_needs_no_account(seeded):
    response = APIClient().post(
        f"{BASE}/tools/points/de_opportunity_card/",
        {
            "inputs": {
                "qualification": "degree",
                "german": "B1",
                "english": "B2",
                "age": 29,
                "years_last_five": 3,
            }
        },
        format="json",
    )
    assert response.status_code == 200
    assert response.json()["meets_threshold"] is True


def test_a_missing_table_is_a_clear_404(ai_client, candidate):
    response = ai_client.get(f"{BASE}/me/points/ca_crs/")
    assert (response.status_code, response.json()["code"]) == (404, "no_scheme")
