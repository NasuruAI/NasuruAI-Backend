"""apps.catalogue.bridge: the agency's programmes reach study search."""

from datetime import date
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.catalogue import bridge
from apps.catalogue.models import Institution, Intake, Programme
from apps.catalogue.signals import deadline_changed
from apps.schools.models import Country, School
from apps.schools.models import Programme as AgencyProgramme
from apps.sources import fx
from apps.sources.models import FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


def applyboard(level, intakes):
    return {
        "applyboard": {
            "program_level": level,
            "program_intakes": intakes,
            "imported_at": "2026-12-01T10:00:00+00:00",
        }
    }


@pytest.fixture
def germany(db):
    country = Country.objects.create(name="Germany", iso_code="DE")
    school = School.objects.create(
        name="Example University of Applied Sciences", slug="example-uas", country=country, city="Berlin"
    )
    master = AgencyProgramme.objects.create(
        school=school,
        name="M.Sc. Data Science",
        slug="msc-data-science",
        level="postgraduate",
        duration_months=24,
        tuition_amount=Decimal("0"),
        tuition_currency="EUR",
        language_of_instruction="eng",
        attributes=applyboard(
            "masters_degree",
            [{"startDate": "2027-10-01", "openDate": "2027-03-01", "submissionDeadline": "2027-07-15"}],
        ),
    )
    diploma = AgencyProgramme.objects.create(
        school=school,
        name="Certificate in Logistics",
        slug="cert-logistics",
        level="undergraduate",
        duration_months=12,
        tuition_amount=Decimal("4000"),
        tuition_currency="EUR",
        language_of_instruction="deu",
        attributes=applyboard("certificate", [{"startDate": "2027-04-01"}]),
    )
    AgencyProgramme.objects.create(
        school=school, name="German A1", slug="german-a1", level="language", duration_months=3
    )
    AgencyProgramme.objects.create(
        school=school, name="B.A. Design", slug="ba-design", level="undergraduate", duration_months=None
    )
    return {"school": school, "master": master, "diploma": diploma}


def test_sync_copies_schools_programmes_and_intakes(germany):
    result = bridge.sync(["DE"])

    assert (result.created, result.institutions, result.intakes) == (2, 1, 2)
    assert result.skipped == {"no duration": 1, "not a study programme (school or language course)": 1}
    institution = Institution.objects.get(country="DE")
    assert institution.name == "Example University of Applied Sciences" and institution.city == "Berlin"

    master = Programme.objects.get(external_ref=f"schools:{germany['master'].pk}")
    assert (master.level, master.language, master.duration_months) == ("master", "en", 24)
    assert master.tuition_amount == Decimal("0") and master.tuition_currency == "EUR"
    assert master.source.url == bridge.SOURCE_URL
    assert master.verified_at.date() == date(2026, 12, 1)
    intake = master.intakes.get()
    assert (intake.starts_on, intake.applications_open, intake.deadline) == (
        date(2027, 10, 1),
        date(2027, 3, 1),
        date(2027, 7, 15),
    )

    diploma = Programme.objects.get(external_ref=f"schools:{germany['diploma'].pk}")
    assert (diploma.level, diploma.language) == ("diploma", "de")


def test_programme_length_comes_from_applyboard_when_the_agency_field_is_empty(germany):
    # On prod most Canadian, US and UK rows carry their length only in the
    # ApplyBoard data, in months; without this they were all skipped.
    bachelor = AgencyProgramme.objects.create(
        school=germany["school"],
        name="BSc Computer Science",
        slug="bsc-cs",
        level="undergraduate",
        duration_months=None,
        attributes={
            "applyboard": {
                **applyboard("bachelors_degree", [])["applyboard"],
                "max_length": 48,
                "min_length": 48,
            }
        },
    )
    result = bridge.sync(["DE"])

    assert result.created == 3
    assert result.skipped["no duration"] == 1  # B.A. Design has no length anywhere
    assert Programme.objects.get(external_ref=f"schools:{bachelor.pk}").duration_months == 48


@pytest.mark.parametrize(
    ("field", "applyboard_data", "months"),
    [
        (24, {"max_length": 48}, 24),  # the agency's own field wins
        (None, {"max_length": 48, "min_length": 36}, 48),
        (None, {"min_length": "36"}, 36),
        (None, {"max_length": 0, "min_length": 12}, 12),
        (None, {"max_length": "n/a"}, None),
        (None, {}, None),
    ],
)
def test_duration_of(field, applyboard_data, months):
    programme = AgencyProgramme(duration_months=field, attributes={"applyboard": applyboard_data})
    assert bridge.duration_of(programme) == months


def test_sync_is_idempotent_moves_deadlines_and_deactivates(germany, django_capture_on_commit_callbacks):
    bridge.sync(["DE"])
    intake = Intake.objects.get(programme__external_ref=f"schools:{germany['master'].pk}")

    master = germany["master"]
    master.attributes = applyboard(
        "masters_degree", [{"startDate": "2027-10-01", "submissionDeadline": "2027-06-30"}]
    )
    master.save()
    germany["diploma"].archived_at = timezone.now()
    germany["diploma"].save()

    heard = []

    def listener(sender, **kwargs):
        heard.append({k: v for k, v in kwargs.items() if k != "signal"})

    deadline_changed.connect(listener)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            result = bridge.sync(["DE"])
    finally:
        deadline_changed.disconnect(listener)

    assert (result.created, result.updated, result.deactivated, result.intakes) == (0, 1, 1, 0)
    assert Programme.objects.filter(external_ref__startswith="schools:").count() == 2
    intake.refresh_from_db()
    assert intake.deadline == date(2027, 6, 30)  # the same intake row, moved
    assert heard == [{"intake_id": intake.pk, "old": date(2027, 7, 15), "new": date(2027, 6, 30)}]
    assert not Programme.objects.get(external_ref=f"schools:{germany['diploma'].pk}").is_active


def test_a_deadline_after_the_start_is_dropped(germany):
    master = germany["master"]
    master.attributes = applyboard(
        "masters_degree", [{"startDate": "2027-10-01", "submissionDeadline": "2027-11-01"}]
    )
    master.save()
    bridge.sync(["DE"])
    assert Intake.objects.get(programme__external_ref=f"schools:{master.pk}").deadline is None


def test_synced_programmes_show_in_study_search_as_check_with_the_school(ai_client, ai_user, germany):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "DE")
    bridge.sync(["DE"])

    response = ai_client.get(f"{BASE}/study/programmes/")
    assert response.status_code == 200
    assert response.data["count"] == 2
    row = next(r for r in response.data["results"] if r["name"] == "M.Sc. Data Science")
    assert row["admissibility"] == "maybe"

    detail = ai_client.get(f"{BASE}/study/programmes/{row['id']}/").data
    assert detail["admissibility_checks"][-1]["outcome"] == "unknown"
    assert "entry requirements" in detail["admissibility_checks"][-1]["detail"]


def test_the_command_syncs_and_rejects_unknown_destinations(germany, capsys):
    call_command("sync_school_catalogue", "--country", "de")
    assert "2 programmes added" in capsys.readouterr().out
    with pytest.raises(CommandError):
        call_command("sync_school_catalogue", "--country", "AU")


def test_rates_are_read_once_inside_cached_rates(db):
    source = Source.objects.create(name="Rates", url="https://rates.example.gov/")
    FxRate.objects.create(source=source, base="EUR", rate=Decimal("1700"), as_of=date(2026, 9, 1))
    with fx.cached_rates(), CaptureQueriesContext(connection) as queries:
        for _ in range(5):
            assert fx.convert(Decimal("10"), "EUR").converted == Decimal("17000")
        for _ in range(3):
            with pytest.raises(fx.NoRate):
                fx.convert(Decimal("10"), "JPY")
    assert len(queries) <= 2 + 2 * len(fx.KIND_PREFERENCE)


def test_past_the_scoring_cap_cost_sorts_score_the_cheapest_first(ai_client, ai_user, germany, monkeypatch):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "DE")
    bridge.sync(["DE"])
    monkeypatch.setattr("apps.catalogue.services.MAX_SCORED", 1)

    # "Certificate in Logistics" comes first by name, but the master's is tuition-free.
    cheapest = ai_client.get(f"{BASE}/study/programmes/", {"sort": "cost"})
    assert [row["name"] for row in cheapest.data["results"]] == ["M.Sc. Data Science"]
    by_name = ai_client.get(f"{BASE}/study/programmes/", {"sort": "name"})
    assert [row["name"] for row in by_name.data["results"]] == ["Certificate in Logistics"]
