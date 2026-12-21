"""Applying to a study programme: one live application per programme, its
school's details for the application page, and a checklist straight away."""

import pytest

from apps.applications.models import Application
from apps.schools.models import Programme, School


@pytest.mark.django_db
class TestApplyFromStudy:
    def test_the_application_page_gets_the_school_and_its_checklist(
        self, as_student, school, programme, requirement_set
    ):
        school.attributes = {"applyboard": {"logo_url": "https://cdn.example/hwr.png"}}
        school.save()
        response = as_student.post(
            "/api/applications/",
            {"school": str(school.pk), "programme": str(programme.pk), "intake": "October 2027"},
            format="json",
        )
        assert response.status_code == 201, response.json()
        body = response.json()
        assert (body["school_city"], body["school_country"], body["school_logo_url"]) == (
            "Berlin",
            "Germany",
            "https://cdn.example/hwr.png",
        )
        checklist = as_student.get(f"/api/applications/{body['id']}/checklist/")
        assert checklist.status_code == 200 and checklist.json()["items"]

    def test_one_live_application_per_programme(self, as_student, school, programme, requirement_set):
        body = {"school": str(school.pk), "programme": str(programme.pk), "intake": "October 2027"}
        assert as_student.post("/api/applications/", body, format="json").status_code == 201
        again = as_student.post("/api/applications/", {**body, "intake": "April 2028"}, format="json")
        assert again.status_code == 400
        assert "already have an application" in again.json()["programme"][0]

        # A withdrawn application doesn't count: you can apply for a later intake.
        Application.objects.filter(programme=programme).update(status=Application.Status.WITHDRAWN)
        later = {**body, "intake": "April 2028"}
        assert as_student.post("/api/applications/", later, format="json").status_code == 201

    def test_applications_can_be_found_by_programme(self, as_student, school, programme, requirement_set):
        other = Programme.objects.create(school=school, name="MBA")
        for chosen in (programme, other):
            as_student.post(
                "/api/applications/",
                {"school": str(school.pk), "programme": str(chosen.pk), "intake": "October 2027"},
                format="json",
            )
        found = as_student.get("/api/applications/", {"programme": str(other.pk)}).json()
        assert [row["programme_name"] for row in found["results"]] == ["MBA"]

    def test_the_programme_must_belong_to_the_school(self, as_student, school, programme):
        elsewhere = School.objects.create(name="Elsewhere", country=school.country)
        response = as_student.post(
            "/api/applications/",
            {"school": str(elsewhere.pk), "programme": str(programme.pk), "intake": "October 2027"},
            format="json",
        )
        assert response.status_code == 400 and "programme" in response.json()
