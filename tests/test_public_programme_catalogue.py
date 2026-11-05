from datetime import date
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.schools.models import Country, Programme, School


@pytest.mark.django_db
def test_public_programme_search_filters_and_pagination():
    canada = Country.objects.create(name="Canada", iso_code="CA")
    germany = Country.objects.create(name="Germany", iso_code="DE")
    toronto = School.objects.create(
        name="North University",
        slug="north-university",
        country=canada,
        city="Toronto",
        attributes={"applyboard": {"province": "Ontario", "logo_url": "https://example.test/logo.png"}},
    )
    berlin = School.objects.create(
        name="Berlin College",
        slug="berlin-college",
        country=germany,
        city="Berlin",
    )
    Programme.objects.create(
        school=toronto,
        name="MSc Data Science",
        slug="data-science",
        level=Programme.Level.POSTGRADUATE,
        tuition_amount=Decimal("12000"),
        tuition_currency="CAD",
        language_of_instruction="English",
        intakes=["2027-01-01"],
        application_deadline=date(2026, 12, 1),
        attributes={
            "applyboard": {
                "program_level_label": "Master's Degree",
                "min_length": 16,
                "max_length": 24,
                "application_fee": 100,
                "tags": ["scholarships_available"],
                "success_score": {"label": "High"},
            },
            "private_note": "must not be public",
        },
    )
    Programme.objects.create(
        school=toronto,
        name="BA History",
        slug="history",
        level=Programme.Level.UNDERGRADUATE,
        tuition_amount=Decimal("9000"),
        tuition_currency="CAD",
        language_of_instruction="English",
        intakes=["2028-09-01"],
    )
    Programme.objects.create(
        school=berlin,
        name="MSc Data Systems",
        slug="data-systems",
        level=Programme.Level.POSTGRADUATE,
        tuition_amount=Decimal("8000"),
        tuition_currency="EUR",
        language_of_instruction="German",
        intakes=["2027-04-01"],
    )

    response = APIClient().get(
        "/api/catalogue/programmes/",
        {
            "q": "Data",
            "country": "ca",
            "level": Programme.Level.POSTGRADUATE,
            "tuition_min": "10000",
            "currency": "CAD",
            "intake_year": "2027",
            "page_size": "1",
        },
    )

    assert response.status_code == 200
    assert response.data["count"] == 1
    assert len(response.data["results"]) == 1
    result = response.data["results"][0]
    assert result["name"] == "MSc Data Science"
    assert result["school"]["country_code"] == "CA"
    assert result["school"]["province"] == "Ontario"
    assert result["applyboard"]["application_fee"] == 100
    assert "private_note" not in result
    assert "commission_notes" not in result["school"]


@pytest.mark.django_db
def test_public_programme_pagination_limits_page_size_and_hides_inactive_records():
    country = Country.objects.create(name="Australia", iso_code="AU")
    school = School.objects.create(name="Example University", slug="example-university", country=country)
    for index in range(50):
        Programme.objects.create(
            school=school,
            name=f"Programme {index:02}",
            slug=f"programme-{index:02}",
        )
    Programme.objects.create(
        school=school,
        name="Inactive Programme",
        slug="inactive-programme",
        is_active=False,
    )
    hidden_school = School.objects.create(
        name="Inactive School",
        slug="inactive-school",
        country=country,
        is_active=False,
    )
    Programme.objects.create(school=hidden_school, name="Hidden programme", slug="hidden-programme")

    response = APIClient().get("/api/catalogue/programmes/?page_size=200")

    assert response.status_code == 200
    assert response.data["count"] == 50
    assert len(response.data["results"]) == 48
    assert response.data["next"] is not None


@pytest.mark.django_db
def test_public_programme_filter_options_include_available_destinations_and_currencies():
    country = Country.objects.create(name="Ireland", iso_code="IE")
    school = School.objects.create(name="Example University", slug="example-university", country=country)
    Programme.objects.create(
        school=school,
        name="MSc Example",
        slug="msc-example",
        tuition_currency="EUR",
    )

    response = APIClient().get("/api/catalogue/programme-filters/")

    assert response.status_code == 200
    assert response.data["countries"] == [{"code": "IE", "name": "Ireland", "programme_count": 1}]
    assert {"value": "postgraduate", "label": "Postgraduate"} in response.data["levels"]
    assert "EUR" in response.data["currencies"]


@pytest.mark.django_db
def test_tuition_filters_require_currency_and_validate_ranges():
    response = APIClient().get("/api/catalogue/programmes/?tuition_min=100")
    assert response.status_code == 400
    assert "currency" in response.data

    response = APIClient().get("/api/catalogue/programmes/?tuition_min=200&tuition_max=100&currency=EUR")
    assert response.status_code == 400
    assert "tuition_max" in response.data
