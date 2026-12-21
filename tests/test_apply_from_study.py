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


QUESTIONS = {
    "fields": [
        {
            "key": "qualification",
            "label": "Highest qualification",
            "type": "select",
            "options": ["HND", "BSc"],
        },
        {"key": "year", "label": "Year you finished", "type": "number"},
        {"key": "refused", "label": "Ever refused a visa?", "type": "boolean"},
        {"key": "gap", "label": "Explain any gap", "type": "textarea", "required": False},
    ]
}


@pytest.fixture
def questionnaire(requirement_set, category):
    from apps.schools.models import RequirementItem

    return RequirementItem.objects.create(
        requirement_set=requirement_set,
        category=category,
        label="Application questionnaire",
        evidence_type="form",
        data_spec=QUESTIONS,
    )


@pytest.mark.django_db
class TestAnsweringRequirements:
    def _apply(self, api, school, programme) -> tuple[str, dict]:
        created = api.post(
            "/api/applications/",
            {"school": str(school.pk), "programme": str(programme.pk), "intake": "October 2027"},
            format="json",
        ).json()
        items = api.get(f"/api/applications/{created['id']}/checklist/").json()["items"]
        return created["id"], next(item for item in items if item["label"] == "Application questionnaire")

    def test_answers_are_checked_saved_and_sent_for_review(
        self, as_student, school, programme, requirement_set, questionnaire
    ):
        _, item = self._apply(as_student, school, programme)
        assert [q["key"] for q in item["questions"]] == ["qualification", "year", "refused", "gap"]
        url = f"/api/checklist-items/{item['id']}/answer/"

        bad = as_student.post(url, {"data": {"qualification": "PhD", "year": "soon"}}, format="json")
        assert bad.status_code == 400
        assert set(bad.json()) - {"detail", "code"} == {"qualification", "year", "refused"}

        good = as_student.post(
            url,
            {"data": {"qualification": "HND", "year": "2021", "refused": False, "extra": "dropped"}},
            format="json",
        )
        assert good.status_code == 200, good.json()
        assert good.json()["status"] == "pending_review"

        from apps.applications.models import ChecklistItemInstance

        saved = ChecklistItemInstance.objects.get(pk=item["id"])
        assert saved.data == {"qualification": "HND", "year": 2021, "refused": False}

    def test_only_the_owner_answers_and_settled_items_stay_settled(
        self, as_student, api, student, other_student, school, programme, requirement_set, questionnaire
    ):
        _, item = self._apply(as_student, school, programme)
        url = f"/api/checklist-items/{item['id']}/answer/"
        api.force_authenticate(user=other_student.user)
        assert api.post(url, {"data": {}}, format="json").status_code == 404

        from apps.applications.models import ChecklistItemInstance

        ChecklistItemInstance.objects.filter(pk=item["id"]).update(status="verified")
        api.force_authenticate(user=student.user)
        answer = {"qualification": "BSc", "year": 2020, "refused": True}
        assert api.post(url, {"data": answer}, format="json").status_code == 409

    def test_a_document_item_has_nothing_to_answer(self, as_student, school, programme, requirement_set):
        app_id = as_student.post(
            "/api/applications/",
            {"school": str(school.pk), "programme": str(programme.pk), "intake": "October 2027"},
            format="json",
        ).json()["id"]
        item = as_student.get(f"/api/applications/{app_id}/checklist/").json()["items"][0]
        assert item["questions"] == []
        response = as_student.post(f"/api/checklist-items/{item['id']}/answer/", {"data": {}}, format="json")
        assert response.status_code == 400


def test_the_default_set_gains_the_questionnaire_once(db):
    from django.core.management import call_command

    from apps.schools.models import RequirementItem, SchoolRequirementSet

    call_command("seed_default_requirements")
    default = SchoolRequirementSet.objects.get(is_default=True)
    item = default.items.get(label="Application questionnaire")
    assert item.evidence_type == "form" and len(item.data_spec["fields"]) == 8
    item.delete()  # a default seeded before the questionnaire existed
    call_command("seed_default_requirements")
    call_command("seed_default_requirements")
    assert RequirementItem.objects.filter(label="Application questionnaire").count() == 1
