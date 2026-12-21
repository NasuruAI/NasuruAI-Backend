"""Study search reads the agency's programmes table directly: no copy.

``apps.schools.study`` works out what search needs from each programme's own
fields on save; ``apps.catalogue.intakes`` turns its intake dates into rows."""

from datetime import date
from decimal import Decimal

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.candidates import services as candidate_services
from apps.catalogue import intakes
from apps.catalogue.models import Intake
from apps.catalogue.signals import deadline_changed
from apps.schools import study
from apps.schools.models import Country, Programme, School
from apps.sources import fx
from apps.sources.models import FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


def applyboard(level, dates, **extra):
    return {
        "applyboard": {
            "program_level": level,
            "program_intakes": dates,
            "imported_at": "2026-12-01T10:00:00+00:00",
            **extra,
        }
    }


@pytest.fixture
def germany(db):
    country = Country.objects.create(name="Germany", iso_code="DE")
    school = School.objects.create(
        name="Example University of Applied Sciences", slug="example-uas", country=country, city="Berlin"
    )
    master = Programme.objects.create(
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
    diploma = Programme.objects.create(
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
    language = Programme.objects.create(
        school=school, name="German A1", slug="german-a1", level="language", duration_months=3
    )
    no_length = Programme.objects.create(
        school=school, name="B.A. Design", slug="ba-design", level="undergraduate", duration_months=None
    )
    return {
        "school": school,
        "master": master,
        "diploma": diploma,
        "language": language,
        "no_length": no_length,
    }


def test_saving_a_programme_fills_in_what_study_search_reads(germany):
    master, diploma = germany["master"], germany["diploma"]
    assert (master.study_level, master.language, master.duration_months) == ("master", "en", 24)
    assert (diploma.study_level, diploma.language) == ("diploma", "de")
    assert germany["language"].study_level == ""  # a language course isn't a study programme
    assert germany["no_length"].study_level == "bachelor"  # from the agency's own level

    # A researcher's level is kept, unless ApplyBoard says otherwise.
    germany["no_length"].study_level = "foundation"
    germany["no_length"].save()
    germany["no_length"].refresh_from_db()
    assert germany["no_length"].study_level == "foundation"
    master.study_level = "doctorate"
    master.save(update_fields=["study_level"])
    master.refresh_from_db()
    assert master.study_level == "master"


def test_programme_length_comes_from_applyboard_when_the_agency_field_is_empty(germany):
    # On prod most Canadian, US and UK rows carry their length only in the
    # ApplyBoard data, in months.
    bachelor = Programme.objects.create(
        school=germany["school"],
        name="BSc Computer Science",
        slug="bsc-cs",
        level="undergraduate",
        duration_months=None,
        attributes=applyboard("bachelors", [], max_length=48, min_length=48),
    )
    assert (bachelor.study_level, bachelor.duration_months) == ("bachelor", 48)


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
    programme = Programme(duration_months=field, attributes={"applyboard": applyboard_data})
    assert study.duration_of(programme) == months


def test_refresh_fills_rows_written_in_bulk(germany):
    Programme.objects.bulk_create(
        [
            Programme(
                school=germany["school"],
                name="PhD Physics",
                slug="phd-physics",
                language_of_instruction="German",
                attributes=applyboard("doctoral_phd", [], max_length=36),
            )
        ]
    )
    phd = Programme.objects.get(slug="phd-physics")
    assert phd.study_level == ""  # bulk_create skips save()
    assert study.refresh(Programme.objects.all()) == 1
    phd.refresh_from_db()
    assert (phd.study_level, phd.language, phd.duration_months) == ("doctorate", "de", 36)


def test_sync_adds_intakes_moves_deadlines_and_is_idempotent(germany, django_capture_on_commit_callbacks):
    assert intakes.sync(["DE"]) == {"refreshed": 0, "intakes": 2}
    intake = Intake.objects.get(programme=germany["master"])
    assert (intake.starts_on, intake.applications_open, intake.deadline) == (
        date(2027, 10, 1),
        date(2027, 3, 1),
        date(2027, 7, 15),
    )

    master = germany["master"]
    master.attributes = applyboard(
        "masters_degree", [{"startDate": "2027-10-01", "submissionDeadline": "2027-06-30"}]
    )
    master.save()
    heard = []

    def listener(sender, **kwargs):
        heard.append({k: v for k, v in kwargs.items() if k != "signal"})

    deadline_changed.connect(listener)
    try:
        with django_capture_on_commit_callbacks(execute=True):
            assert intakes.sync(["DE"])["intakes"] == 0
    finally:
        deadline_changed.disconnect(listener)
    intake.refresh_from_db()
    assert intake.deadline == date(2027, 6, 30)  # the same intake row, moved
    assert heard == [{"intake_id": intake.pk, "old": date(2027, 7, 15), "new": date(2027, 6, 30)}]


def test_a_deadline_after_the_start_is_dropped(germany):
    master = germany["master"]
    master.attributes = applyboard(
        "masters_degree", [{"startDate": "2027-10-01", "submissionDeadline": "2027-11-01"}]
    )
    master.save()
    intakes.sync(["DE"])
    assert Intake.objects.get(programme=master).deadline is None


def test_agency_programmes_show_in_study_search_as_check_with_the_school(ai_client, ai_user, germany):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "DE")

    response = ai_client.get(f"{BASE}/study/programmes/")
    assert response.status_code == 200
    # Not the language course, and not the one with no length.
    assert sorted(r["name"] for r in response.data["results"]) == [
        "Certificate in Logistics",
        "M.Sc. Data Science",
    ]
    row = next(r for r in response.data["results"] if r["name"] == "M.Sc. Data Science")
    assert row["id"] == str(germany["master"].pk)  # the agency's own programme
    assert row["admissibility"] == "maybe"
    assert row["institution"] == {
        "id": str(germany["school"].pk),
        "name": "Example University of Applied Sciences",
        "city": "Berlin",
        "country": "DE",
    }
    assert row["source"]["name"] == "Nasuru Agency"  # entered by the agency, no outside source

    detail = ai_client.get(f"{BASE}/study/programmes/{row['id']}/").data
    assert detail["admissibility_checks"][-1]["outcome"] == "unknown"
    assert "entry requirements" in detail["admissibility_checks"][-1]["detail"]


def test_archived_or_inactive_programmes_and_schools_are_hidden(ai_client, ai_user, germany):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "DE")
    germany["diploma"].archived_at = timezone.now()
    germany["diploma"].save()
    names = [r["name"] for r in ai_client.get(f"{BASE}/study/programmes/").data["results"]]
    assert names == ["M.Sc. Data Science"]
    School.objects.filter(pk=germany["school"].pk).update(is_active=False)
    assert ai_client.get(f"{BASE}/study/programmes/").data["count"] == 0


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
    monkeypatch.setattr("apps.catalogue.services.MAX_SCORED", 1)

    # "Certificate in Logistics" comes first by name, but the master's is tuition-free.
    cheapest = ai_client.get(f"{BASE}/study/programmes/", {"sort": "cost"})
    assert [row["name"] for row in cheapest.data["results"]] == ["M.Sc. Data Science"]
    by_name = ai_client.get(f"{BASE}/study/programmes/", {"sort": "name"})
    assert [row["name"] for row in by_name.data["results"]] == ["Certificate in Logistics"]
