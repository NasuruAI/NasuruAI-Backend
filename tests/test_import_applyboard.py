from contextlib import nullcontext
from datetime import timedelta
from types import SimpleNamespace

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone

from apps.schools.management.commands.import_applyboard import (
    LEVEL_MAPPING,
    PROGRAM_LEVELS,
)
from apps.schools.models import Country, Programme, School


class FakeResponse:
    def __init__(self, total, rows):
        self.status_code = 200
        self._payload = {"meta": {"counts": {"total": total}}, "data": rows}

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


def applyboard_programme(
    *,
    programme_id="123",
    school_id="456",
    level="masters_degree",
    name="Example Master's Programme",
    country_code="CA",
):
    # Dates are relative to today so the fixture never goes stale: the importer
    # keeps only deadlines and opens that are still in the future, so a hardcoded
    # past date would silently drop to None once it elapsed.
    today = timezone.localdate()
    open_date = (today - timedelta(days=60)).isoformat()
    start_date = (today + timedelta(days=120)).isoformat()
    submission_deadline = (today + timedelta(days=30)).isoformat()
    return {
        "id": programme_id,
        "type": "program",
        "attributes": {
            "id": int(programme_id),
            "name": name,
            "programLevel": level,
            "currency": "USD",
            "tuition": 12000,
            "languageOfInstructionCode": "eng",
            "minLength": 16,
            "maxLength": 16,
            "slug": "example-programme",
            "programIntakes": [
                {
                    "id": 789,
                    "openDate": open_date,
                    "startDate": start_date,
                    "submissionDeadline": submission_deadline,
                }
            ],
            "school": {
                "id": int(school_id),
                "name": "Example University",
                "city": "Toronto",
                "province": "Ontario",
                "countryCode": country_code,
                "slug": "example-university",
                "logoThumbnailUrl": "https://example.test/logo.png",
            },
            "tags": ["popular_programs"],
        },
    }


def test_program_levels_preserve_school_programme_categories():
    assert len(PROGRAM_LEVELS) == 25
    assert LEVEL_MAPPING["grade_12"] == Programme.Level.SECONDARY
    assert LEVEL_MAPPING["english"] == Programme.Level.LANGUAGE
    assert LEVEL_MAPPING["doctoral_phd"] == Programme.Level.DOCTORATE


@pytest.mark.django_db
def test_import_applyboard_upserts_records_and_keeps_source_ids(monkeypatch, capsys):
    row = applyboard_programme()
    calls = []

    def fake_get(self, url, *, params, timeout):
        calls.append(params)
        return FakeResponse(1, [row])

    monkeypatch.setattr("apps.schools.management.commands.import_applyboard.requests.Session.get", fake_get)

    call_command(
        "import_applyboard",
        "--country",
        "ca",
        "--level",
        "masters_degree",
        "--delay",
        "0",
    )
    school = School.objects.get()
    programme = Programme.objects.get()
    assert school.country == Country.objects.get(iso_code="CA")
    assert school.attributes["applyboard"]["school_id"] == "456"
    assert programme.attributes["applyboard"]["program_id"] == "123"
    assert programme.attributes["applyboard"]["program_level_label"] == "Master's Degree"
    assert programme.level == Programme.Level.POSTGRADUATE
    assert programme.tuition_currency == "USD"
    intake = row["attributes"]["programIntakes"][0]
    assert programme.intakes == [intake["startDate"]]
    assert str(programme.application_deadline) == intake["submissionDeadline"]
    assert calls[0]["page[size]"] == 100
    assert "Imported 1 program records" in capsys.readouterr().out

    call_command(
        "import_applyboard",
        "--country",
        "ca",
        "--level",
        "masters_degree",
        "--delay",
        "0",
    )
    assert School.objects.count() == 1
    assert Programme.objects.count() == 1


@pytest.mark.django_db
def test_capped_result_partitions_are_limited_and_explicitly_reported(monkeypatch, capsys):
    calls = []
    row = applyboard_programme(level="bachelors", country_code="US")

    def fake_import(self, row, country, level, school_cache):
        return SimpleNamespace(pk=1), SimpleNamespace(pk=2)

    def fake_get(self, url, *, params, timeout):
        calls.append(params["page[number]"])
        rows = [row] * 100
        return FakeResponse(10000, rows)

    monkeypatch.setattr("apps.schools.management.commands.import_applyboard.requests.Session.get", fake_get)
    monkeypatch.setattr(
        "apps.schools.management.commands.import_applyboard.Command._import_programme", fake_import
    )
    monkeypatch.setattr(
        "apps.schools.management.commands.import_applyboard.transaction.atomic",
        lambda *args, **kwargs: nullcontext(),
    )

    call_command(
        "import_applyboard",
        "--country",
        "us",
        "--level",
        "bachelors",
        "--delay",
        "0",
    )

    assert calls == list(range(1, 101))
    error = capsys.readouterr().err
    assert "INCOMPLETE" in error
    assert "us/bachelors" in error


@pytest.mark.django_db
def test_short_final_page_reports_changed_result_set_and_continues(monkeypatch, capsys):
    row = applyboard_programme()

    def fake_import(self, row, country, level, school_cache):
        return SimpleNamespace(pk=1), SimpleNamespace(pk=2)

    def fake_get(self, url, *, params, timeout):
        if params["page[number]"] == 1:
            return FakeResponse(162, [row] * 100)
        return FakeResponse(153, [row] * 53)

    monkeypatch.setattr("apps.schools.management.commands.import_applyboard.requests.Session.get", fake_get)
    monkeypatch.setattr(
        "apps.schools.management.commands.import_applyboard.Command._import_programme", fake_import
    )
    monkeypatch.setattr(
        "apps.schools.management.commands.import_applyboard.transaction.atomic",
        lambda *args, **kwargs: nullcontext(),
    )

    call_command(
        "import_applyboard",
        "--country",
        "ca",
        "--level",
        "masters_degree",
        "--delay",
        "0",
    )

    captured = capsys.readouterr()
    assert "page 2/2" in captured.out
    assert "CHANGING RESULT SET" in captured.err


@pytest.mark.django_db
def test_empty_partition_is_skipped(monkeypatch, capsys):
    def fake_get(self, url, *, params, timeout):
        return FakeResponse(0, [])

    monkeypatch.setattr("apps.schools.management.commands.import_applyboard.requests.Session.get", fake_get)

    call_command(
        "import_applyboard",
        "--country",
        "ca",
        "--level",
        "masters_degree",
        "--delay",
        "0",
    )

    assert "Imported 0 program records" in capsys.readouterr().out


@pytest.mark.django_db
def test_invalid_programme_level_fails_without_saving_records(monkeypatch):
    row = applyboard_programme()
    row["attributes"]["programLevel"] = "unrecognized"

    def fake_get(self, url, *, params, timeout):
        return FakeResponse(1, [row])

    monkeypatch.setattr("apps.schools.management.commands.import_applyboard.requests.Session.get", fake_get)

    with pytest.raises(CommandError, match="unknown ApplyBoard program level"):
        call_command(
            "import_applyboard",
            "--country",
            "ca",
            "--level",
            "masters_degree",
            "--delay",
            "0",
        )

    assert School.objects.count() == 0
    assert Programme.objects.count() == 0
