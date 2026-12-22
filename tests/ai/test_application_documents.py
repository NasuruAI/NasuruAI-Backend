"""An application's requirements met from what the student already has: the
candidate vault, documents Nasuru writes from the profile (a CV, a statement
of purpose in the destination's convention), or an earlier application."""

import tempfile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from jobs_support import settle

from apps.answerpacks import documents, write
from apps.answerpacks.models import GeneratedDocument
from apps.applications.models import Application, ChecklistItemInstance, StudentDocument
from apps.applications.services import ensure_checklist
from apps.billing.models import Plan
from apps.candidates import services as candidate_services
from apps.candidates.models import DocumentAccess
from apps.schools.models import RequirementItem

pytestmark = pytest.mark.django_db
PDF = b"%PDF-1.4\n%fake passport\n"
STATEMENT = (
    "I studied statistics at the University of Lagos. "
    "I have worked as a data analyst at First Bank since 2019.\n\n"
    "This programme's focus on international business is why I am applying."
)


@pytest.fixture(autouse=True)
def short_media_root(settings):
    """Uploads nest four ids deep; pytest's own tmp path would push that past
    Windows' 260-character path limit."""
    with tempfile.TemporaryDirectory(prefix="m", ignore_cleanup_errors=True) as root:
        settings.MEDIA_ROOT = root
        yield


@pytest.fixture(autouse=True)
def plans():
    call_command("seed_plans")
    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 3, "coaching_session": 0})


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.add_fact(
        candidate,
        "work",
        {"title": "Data Analyst", "employer": "First Bank", "start": "2019-01", "current": True},
    )
    candidate_services.add_fact(
        candidate,
        "education",
        {"qualification": "B.Sc. Statistics", "level": "bachelor", "institution": "University of Lagos"},
    )
    return candidate


@pytest.fixture
def items(ai_user, school, programme, requirement_set, category):
    for label in ("CV / resume", "Statement of purpose"):
        RequirementItem.objects.create(
            requirement_set=requirement_set, category=category, label=label, display_order=9
        )
    requirement_set.publish()
    application = Application.objects.create(
        student=ai_user.student_profile, school=school, programme=programme, intake="October 2027"
    )
    checklist = ensure_checklist(application)
    return {item.label: item for item in checklist.items.all()}


def url(item, action):
    return f"/api/checklist-items/{item.pk}/{action}/"


def statement_answer(candidate):
    work = str(candidate.facts.get(kind="work").pk)
    education = str(candidate.facts.get(kind="education").pk)
    first, second, third = write.sentences(STATEMENT)
    return {
        "answer": STATEMENT,
        "claims": [
            {"sentence": first, "sources": [education]},
            {"sentence": second, "sources": [work]},
            {"sentence": third, "sources": ["job"]},
        ],
    }


def test_the_passport_from_onboarding_is_offered_and_used(ai_client, ai_user, candidate, items):
    upload = SimpleUploadedFile("passport.pdf", PDF, content_type="application/pdf")
    vault_doc = candidate_services.add_document(candidate, upload, "passport_bio").document
    passport = items["Passport"]

    found = ai_client.get(url(passport, "sources")).json()
    assert found["builder"] == ""
    assert [(d["origin"], d["id"]) for d in found["documents"]] == [("vault", str(vault_doc.pk))]

    used = ai_client.post(
        url(passport, "attach"), {"origin": "vault", "id": str(vault_doc.pk)}, format="json"
    )
    assert used.status_code == 200, used.json()
    assert used.json()["status"] == "pending_review"
    passport.refresh_from_db()
    upload_row = passport.document.current_upload
    with upload_row.file.open("rb") as stored:
        assert upload_row.original_filename == "passport.pdf" and stored.read() == PDF
    # Copying it out of the encrypted vault is on the access log.
    assert DocumentAccess.objects.filter(document_id=vault_doc.pk, action="share").exists()

    # The next application offers the copy already sent.
    other = Application.objects.create(
        student=ai_user.student_profile,
        school=passport.checklist.application.school,
        programme=passport.checklist.application.programme,
        intake="April 2028",
    )
    other_item = ensure_checklist(other).items.get(label="Passport")
    rows = ai_client.get(url(other_item, "sources")).json()["documents"]
    assert ("previous", str(passport.document_id)) in [(d["origin"], d["id"]) for d in rows]


def test_a_document_of_the_wrong_kind_cant_be_attached(ai_client, candidate, items):
    upload = SimpleUploadedFile("statement.pdf", PDF, content_type="application/pdf")
    bank = candidate_services.add_document(candidate, upload, "bank_statement").document
    response = ai_client.post(
        url(items["Passport"], "attach"), {"origin": "vault", "id": str(bank.pk)}, format="json"
    )
    assert response.status_code == 404


def test_nasuru_writes_the_statement_of_purpose_for_this_programme(ai_client, candidate, items, fake_llm):
    fake_llm.script("answerpacks.statement", statement_answer(candidate))
    item = items["Statement of purpose"]
    assert ai_client.get(url(item, "sources")).json()["builder_format"] == "Motivation letter"

    started = ai_client.post(url(item, "build"))
    assert started.status_code == 202, started.json()
    settle()
    document = GeneratedDocument.objects.get(pk=started.json()["id"])
    assert (document.status, document.kind, document.country) == ("ready", "statement", "DE")
    assert document.programme == item.checklist.application.programme
    content = document.content
    assert content["subject"] == "Motivation letter: International Business Management"
    assert content["recipient"] == "Admissions, HWR Berlin"
    assert len(content["paragraphs"]) == 2 and document.pages == 1

    # Asking again doesn't write (or charge for) a second one.
    assert ai_client.post(url(item, "build")).status_code == 200

    rows = ai_client.get(url(item, "sources")).json()["documents"]
    assert [(d["origin"], d["status"]) for d in rows] == [("generated", "ready")]
    used = ai_client.post(url(item, "attach"), {"origin": "generated", "id": rows[0]["id"]}, format="json")
    assert used.status_code == 200 and used.json()["status"] == "pending_review"
    item.refresh_from_db()
    with item.document.current_upload.file.open("rb") as stored:
        assert stored.read().startswith(b"%PDF")


def test_the_cv_is_written_in_the_destinations_format(ai_client, candidate, items):
    item = items["CV / resume"]
    found = ai_client.get(url(item, "sources")).json()
    assert (found["builder"], found["builder_format"]) == ("cv", documents.format_for("DE").title)
    started = ai_client.post(url(item, "build"))
    assert started.status_code == 202
    settle()
    assert GeneratedDocument.objects.get(pk=started.json()["id"]).country == "DE"


def test_only_the_student_can_use_their_documents(api, staff, items):
    api.force_authenticate(user=staff)
    passport = items["Passport"]
    assert api.get(url(passport, "sources")).status_code in (403, 404)
    assert api.post(url(passport, "build")).status_code in (403, 404)


def test_a_settled_requirement_takes_nothing_more(ai_client, candidate, items):
    passport = items["Passport"]
    ChecklistItemInstance.objects.filter(pk=passport.pk).update(status="verified")
    document = StudentDocument.objects.create(student=passport.checklist.application.student, title="x")
    response = ai_client.post(
        url(passport, "attach"), {"origin": "previous", "id": str(document.pk)}, format="json"
    )
    assert response.status_code == 409


def test_the_statement_needs_a_programme(ai_client, candidate):
    response = ai_client.post("/api/ai/v1/me/generated-documents/", {"kind": "statement"}, format="json")
    assert response.status_code == 400 and response.json()["code"] == "programme_required"
