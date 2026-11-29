"""apps.candidates — profile, documents, extraction, facts, destination, occupation."""

from datetime import date, timedelta

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.utils import timezone

from apps.candidates import schemas, services
from apps.candidates.models import (
    Candidate,
    CandidateDocument,
    DestinationChoice,
    OccupationCode,
    OccupationCrosswalk,
    ProfileFact,
)
from apps.candidates.signals import profile_changed
from apps.core.llm import LlmPermanentError, LlmTransientError
from apps.taskq import api as taskq
from apps.taskq.models import ClockTimestamp, TaskRun

pytestmark = pytest.mark.django_db


def _text_pdf(text: str) -> bytes:
    """A real PDF with a text layer, so the in-code text extractor can read it."""
    import io

    from reportlab.pdfgen import canvas

    buf = io.BytesIO()
    c = canvas.Canvas(buf)
    c.drawString(72, 720, text)
    c.showPage()
    c.save()
    return buf.getvalue()


# Extraction now reads the text layer in code and sends only the text, so the
# fixture PDF must carry real text (the old empty %PDF stub has none).
PDF = _text_pdf("Chidinma Okafor. Data Analyst at Paystack, Lagos. BSc Statistics, Unilag.")
PDF2 = _text_pdf("Second file. Data Analyst at Paystack. BSc Statistics, Second Class Upper.")
# A PNG has no text layer; it stands in for a photo/scan the code cannot read.
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def upload(content=PDF, name="Chidinma CV.pdf"):
    return SimpleUploadedFile(name, content, content_type="application/octet-stream")


@pytest.fixture
def candidate(ai_user):
    return services.get_or_create_candidate(ai_user)


EXTRACTED = {
    "work": [
        {
            "title": "Data Analyst",
            "employer": "Paystack",
            "city": "Lagos",
            "country": "NG",
            "start": "2021-03",
            "end": None,
            "current": True,
            "hours_per_week": None,
            "duties": ["Built dashboards"],
            "skills": ["SQL"],
            "page": 1,
            "excerpt": "Data Analyst, Paystack, Mar 2021 – present",
        },
        {
            "title": "Intern",
            "employer": "Access Bank",
            "city": None,
            "country": "NG",
            "start": "2019-01",
            "end": "2021-99",
            "current": False,
            "hours_per_week": None,
            "duties": [],
            "skills": [],
            "page": 1,
            "excerpt": "bad date on purpose",
        },
    ],
    "education": [
        {
            "qualification": "B.Sc. Statistics",
            "level": "bachelor",
            "field": "Statistics",
            "institution": "University of Lagos",
            "country": "NG",
            "start": "2014",
            "end": "2018",
            "grade": "Second Class Upper",
            "page": 2,
            "excerpt": "B.Sc. Statistics (Second Class Upper)",
        },
    ],
    "certifications": [],
    "test_scores": [
        {
            "test": "IELTS",
            "overall": "7.5",
            "components": [{"name": "listening", "score": "8.0"}],
            "taken": "2025-11",
            "page": 2,
            "excerpt": "IELTS 7.5",
        },
    ],
    "languages": [{"language": "English", "level": "C2", "page": 2, "excerpt": "English (fluent)"}],
    "skills": ["SQL", "Python"],
}


def add_and_extract(candidate, fake_llm, content=PDF, script=EXTRACTED, kind="cv"):
    fake_llm.script("candidates.extract_document", script)
    added = services.add_document(candidate, upload(content), kind, owner=candidate.user)
    taskq.drain()
    added.document.refresh_from_db()
    return added


def confirmed(candidate):
    return candidate.facts.filter(status=ProfileFact.Status.CONFIRMED)


# --- Schemas ------------------------------------------------------------------


def test_fact_schemas_normalise_and_reject_nonsense():
    work = schemas.validate_fact(
        "work", {"title": " Analyst ", "employer": "X", "country": "ng", "start": "2021-03"}
    )
    assert work["title"] == "Analyst" and work["country"] == "NG"
    for bad in (
        {"title": "A", "employer": "X", "start": "2021-13"},
        {"title": "A", "employer": "X", "start": "2022-01", "end": "2021-01"},
        {"title": "A", "employer": "X", "current": True, "end": "2023-01"},
        {"title": "A", "employer": "X", "salary": "secret"},  # unknown fields are refused
    ):
        with pytest.raises(ValueError):
            schemas.validate_fact("work", bad)
    with pytest.raises(ValueError):
        schemas.validate_fact("hobby", {})


# --- Documents -------------------------------------------------------------------


def test_an_upload_is_stored_under_an_opaque_key_and_queued_for_reading(candidate):
    added = services.add_document(candidate, upload(), "cv", owner=candidate.user)
    document = added.document
    assert added.created
    assert document.content_type == "application/pdf"
    assert document.status == CandidateDocument.Status.EXTRACTING
    assert document.file.name.startswith(f"candidates/{candidate.pk}/documents/")
    assert "Chidinma" not in document.file.name  # no personal data in object keys
    task = TaskRun.objects.get(pk=added.task_id)
    assert (task.kind, task.queue, task.owner) == ("candidates.extract_document", "llm", candidate.user)


def test_the_same_file_twice_is_one_document_read_once(candidate):
    first = services.add_document(candidate, upload(), "cv")
    second = services.add_document(candidate, upload(), "cv")
    assert not second.created
    assert first.document.pk == second.document.pk
    assert TaskRun.objects.count() == 1


def test_only_real_pdfs_and_images_are_accepted(candidate, monkeypatch):
    with pytest.raises(services.UploadRejected):
        services.add_document(candidate, upload(b"MZ\x90\x00 an executable", "cv.pdf"), "cv")
    monkeypatch.setattr(services, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(services.UploadRejected):
        services.add_document(candidate, upload(), "cv")
    assert not CandidateDocument.objects.exists()


def test_a_passport_is_stored_but_never_sent_to_a_model(candidate, fake_llm):
    added = services.add_document(candidate, upload(PNG, "passport.png"), "passport_bio")
    taskq.drain()
    assert added.document.status == CandidateDocument.Status.NOT_EXTRACTED
    assert added.task_id is None
    assert fake_llm.requests == []


def test_extraction_creates_unconfirmed_facts_with_their_evidence(candidate, fake_llm):
    added = add_and_extract(candidate, fake_llm)
    document = added.document
    assert document.status == CandidateDocument.Status.EXTRACTED
    assert (
        document.facts_extracted == 6
    )  # 1 work (the bad-date one dropped), 1 edu, 1 test, 1 language, 2 skills
    assert "1 items could not be read" in document.extraction_error

    facts = candidate.facts.all()
    assert all(fact.status == ProfileFact.Status.UNCONFIRMED for fact in facts)
    work = facts.get(kind="work")
    assert (work.source_document, work.source_page) == (document, 1)
    assert "Paystack" in work.source_excerpt

    request = fake_llm.calls("candidates.extract_document")[0]
    assert request.tier == "extract"
    # The file never reaches the model: only its text layer, with page markers.
    content = request.messages[0]["content"]
    assert isinstance(content, str)
    assert "[Page 1]" in content
    assert "Paystack" in content  # read from the PDF's own text layer


def test_an_image_without_a_text_layer_is_not_sent_to_the_model(candidate, fake_llm):
    # A photo/scan has no text layer, so there is nothing to extract in code and
    # we never pay to send the file. It is marked failed with a manual-entry hint.
    added = services.add_document(
        candidate, upload(PNG, "certificate.png"), "degree_certificate", owner=candidate.user
    )
    taskq.drain()
    added.document.refresh_from_db()
    assert added.document.status == CandidateDocument.Status.FAILED
    assert "add the details yourself" in added.document.extraction_error
    assert fake_llm.requests == []


def test_facts_already_known_from_another_document_are_not_duplicated(candidate, fake_llm):
    add_and_extract(candidate, fake_llm)
    add_and_extract(candidate, fake_llm, content=PDF2)
    assert candidate.facts.filter(kind="work").count() == 1
    assert candidate.facts.filter(kind="skill").count() == 2


def test_a_retry_reuses_the_stored_extraction_instead_of_paying_again(candidate, fake_llm, monkeypatch):
    real = services.create_facts_from_extraction
    calls = {"n": 0}

    def flaky(document_id, extracted):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database hiccup after the model answered")
        return real(document_id, extracted)

    monkeypatch.setattr(services, "create_facts_from_extraction", flaky)
    fake_llm.script("candidates.extract_document", EXTRACTED)
    added = services.add_document(candidate, upload(), "cv")
    taskq.drain()
    TaskRun.objects.filter(pk=added.task_id).update(not_before=ClockTimestamp())  # the queue's own clock
    taskq.drain()

    assert TaskRun.objects.get(pk=added.task_id).state == TaskRun.State.SUCCEEDED
    assert len(fake_llm.calls("candidates.extract_document")) == 1
    assert candidate.facts.count() == 6


def test_an_unreadable_document_is_marked_failed_not_retried_forever(candidate, fake_llm):
    fake_llm.script("candidates.extract_document", LlmPermanentError("bad request"))
    added = services.add_document(candidate, upload(), "cv")
    taskq.drain()
    added.document.refresh_from_db()
    assert added.document.status == CandidateDocument.Status.FAILED
    assert TaskRun.objects.get(pk=added.task_id).result == {"outcome": "failed"}


def test_a_missing_model_key_marks_the_document_failed_not_stuck(candidate, fake_llm):
    # Without a configured model the backend raises LlmUnavailable. The document
    # must be marked failed, not left stuck in "extracting" forever (the bug that
    # left uploads unreadable while the gateway key was blank).
    from apps.core.llm import LlmUnavailable

    fake_llm.script("candidates.extract_document", LlmUnavailable("no gateway key"))
    added = services.add_document(candidate, upload(), "cv")
    taskq.drain()
    added.document.refresh_from_db()
    assert added.document.status == CandidateDocument.Status.FAILED
    assert TaskRun.objects.get(pk=added.task_id).state == TaskRun.State.SUCCEEDED


def test_a_provider_outage_retries_then_gives_up_gracefully(candidate, fake_llm):
    fake_llm.script("candidates.extract_document", *[LlmTransientError("overloaded")] * 4)
    added = services.add_document(candidate, upload(), "cv")
    for _ in range(4):
        TaskRun.objects.filter(pk=added.task_id).update(not_before=ClockTimestamp())  # the queue's own clock
        taskq.drain()
    added.document.refresh_from_db()
    assert added.document.status == CandidateDocument.Status.FAILED
    assert TaskRun.objects.get(pk=added.task_id).attempts == 4


def test_deleting_a_document_keeps_what_the_candidate_confirmed(candidate, fake_llm):
    added = add_and_extract(candidate, fake_llm)
    work = candidate.facts.get(kind="work")
    services.confirm_fact(candidate, work.pk, work.version)
    services.delete_document(candidate, added.document.pk)
    assert list(candidate.facts.values_list("kind", flat=True)) == ["work"]
    assert candidate.facts.get().source_document is None


# --- Facts -------------------------------------------------------------------------


def test_only_confirmed_facts_reach_the_rules_engine(candidate, fake_llm):
    add_and_extract(candidate, fake_llm)
    profile = services.confirmed_profile(candidate)
    assert profile["work"] == [] and profile["skills"] == []

    work = candidate.facts.get(kind="work")
    services.confirm_fact(candidate, work.pk, work.version)
    profile = services.confirmed_profile(candidate)
    assert [role["employer"] for role in profile["work"]] == ["Paystack"]


def test_confirming_bumps_both_versions_and_announces_after_commit(
    candidate, django_capture_on_commit_callbacks
):
    fact = services.add_fact(candidate, "skill", {"name": "SQL"})
    received = []
    profile_changed.connect(
        lambda **kw: received.append(kw["profile_version"]), weak=False, dispatch_uid="t1"
    )
    try:
        with django_capture_on_commit_callbacks(execute=True):
            updated = services.edit_fact(candidate, fact.pk, fact.version, {"name": "PostgreSQL"})
    finally:
        profile_changed.disconnect(dispatch_uid="t1")
    candidate.refresh_from_db()
    assert updated.version == fact.version + 1
    assert updated.data == {"name": "PostgreSQL"}
    assert received == [candidate.profile_version] == [2]


def test_a_stale_version_is_a_conflict_carrying_the_current_fact(candidate):
    fact = services.add_fact(candidate, "skill", {"name": "SQL"})
    services.edit_fact(candidate, fact.pk, fact.version, {"name": "Excel"})
    with pytest.raises(services.VersionConflict) as info:
        services.edit_fact(candidate, fact.pk, fact.version, {"name": "R"})
    assert info.value.fact.data == {"name": "Excel"}


def test_invalid_edits_change_nothing(candidate):
    fact = services.add_fact(candidate, "work", {"title": "A", "employer": "B"})
    with pytest.raises(ValueError):
        services.edit_fact(candidate, fact.pk, fact.version, {"title": "A", "employer": "B", "start": "soon"})
    fact.refresh_from_db()
    assert fact.version == 1


def test_one_candidate_cannot_touch_anothers_facts(candidate, django_user_model):
    other = services.get_or_create_candidate(
        django_user_model.objects.create_user(email="o@example.com", password="pass-word-1234")
    )
    fact = services.add_fact(other, "skill", {"name": "SQL"})
    with pytest.raises(ProfileFact.DoesNotExist):
        services.confirm_fact(candidate, fact.pk, fact.version)


def test_bulk_confirmation_needs_every_item_viewed_first(candidate, fake_llm):
    add_and_extract(candidate, fake_llm)
    with pytest.raises(services.NotAllViewed) as info:
        services.confirm_all_viewed(candidate)
    assert len(info.value.fact_ids) == 6

    services.mark_viewed(candidate, info.value.fact_ids)
    version_before = Candidate.objects.get(pk=candidate.pk).profile_version
    assert services.confirm_all_viewed(candidate) == 6
    assert Candidate.objects.get(pk=candidate.pk).profile_version == version_before + 1
    assert confirmed(candidate).count() == 6


def test_rejected_facts_are_excluded(candidate):
    fact = services.add_fact(candidate, "skill", {"name": "SQL"})
    services.reject_fact(candidate, fact.pk, fact.version)
    assert services.confirmed_profile(candidate)["skills"] == []


# --- Questionnaire ---------------------------------------------------------------------


def test_the_questionnaire_saves_partially_and_completes_itself(candidate):
    services.save_questionnaire(candidate, {"nationality": "NG"})
    version = Candidate.objects.get(pk=candidate.pk).profile_version
    services.save_questionnaire(candidate, {"nationality": "NG"})  # no change, no bump
    assert Candidate.objects.get(pk=candidate.pk).profile_version == version

    questionnaire = services.save_questionnaire(
        candidate,
        {
            "date_of_birth": date(1999, 5, 1),
            "marital_status": "single",
            "dependants": 0,
            "savings_band": "1m_5m",
            "previous_refusals": False,
            "open_to_study": True,
            "open_to_retrain": False,
        },
    )
    assert questionnaire.completed_at is not None


# --- Destination -----------------------------------------------------------------------


def backdate(choice, **delta):
    DestinationChoice.objects.filter(pk=choice.pk).update(chosen_at=timezone.now() - timedelta(**delta))


def test_the_first_choice_can_be_corrected_within_a_day(candidate):
    first = services.choose_destination(candidate, "de")
    corrected = services.choose_destination(candidate, "GB")
    assert corrected.pk == first.pk
    assert candidate.destinations.count() == 1
    assert services.active_destination(candidate).country == "GB"


def test_switching_waits_thirty_days_after_the_grace_period(candidate):
    first = services.choose_destination(candidate, "DE")
    backdate(first, days=2)
    with pytest.raises(services.SwitchTooSoon) as info:
        services.choose_destination(candidate, "CA")
    assert info.value.allowed_at.date() == (timezone.now() - timedelta(days=2) + timedelta(days=30)).date()
    assert services.destination_status(candidate)["next_switch_allowed_at"] is not None

    backdate(first, days=31)
    second = services.choose_destination(candidate, "CA")
    first.refresh_from_db()
    assert (first.active, second.active, second.country) == (False, True, "CA")
    assert first.archived_at is not None


def test_returning_to_a_country_restores_its_row(candidate):
    germany = services.choose_destination(candidate, "DE")
    backdate(germany, days=31)
    canada = services.choose_destination(candidate, "CA")
    backdate(canada, days=31)
    back = services.choose_destination(candidate, "DE")
    assert back.pk == germany.pk
    assert candidate.destinations.count() == 2
    assert candidate.destinations.filter(active=True).get().country == "DE"


def test_choosing_the_active_country_again_is_a_no_op(candidate):
    choice = services.choose_destination(candidate, "DE")
    backdate(choice, days=2)
    assert services.choose_destination(candidate, "DE").pk == choice.pk


def test_only_supported_destinations(candidate):
    with pytest.raises(services.UnsupportedDestination):
        services.choose_destination(candidate, "AU")


# --- Occupations -------------------------------------------------------------------------


@pytest.fixture
def occupations(tmp_path):
    isco = tmp_path / "isco.csv"
    isco.write_text(
        "code,title\n2120,Mathematicians actuaries and statisticians\n2511,Systems analysts\n2512,Software developers\n",
        encoding="utf-8",
    )
    soc = tmp_path / "soc.csv"
    soc.write_text(
        "Code,Title\n2433,Statisticians\n2134,Programmers and software development professionals\n",
        encoding="utf-8",
    )
    walk = tmp_path / "walk.csv"
    walk.write_text("ISCO,SOC\n2120,2433\n2512,2134\n", encoding="utf-8")
    call_command("import_occupations", "--system", "isco08", "--file", str(isco))
    call_command(
        "import_occupations",
        "--system",
        "soc2020",
        "--file",
        str(soc),
        "--code-column",
        "Code",
        "--title-column",
        "Title",
    )
    call_command(
        "import_crosswalk",
        "--from",
        "isco08",
        "--to",
        "soc2020",
        "--file",
        str(walk),
        "--from-column",
        "ISCO",
        "--to-column",
        "SOC",
    )


def test_occupations_are_imported_and_found_by_fuzzy_title(occupations):
    assert OccupationCode.objects.filter(system="isco08").count() == 3
    assert OccupationCrosswalk.objects.count() == 2
    found = list(services.search_occupations("software develper", "isco08"))
    assert found[0].code == "2512"


def test_suggestions_use_the_destinations_system_and_current_role_first(candidate, occupations):
    services.add_fact(
        candidate, "work", {"title": "Statistician", "employer": "NBS", "start": "2018-01", "end": "2020-12"}
    )
    services.add_fact(
        candidate,
        "work",
        {"title": "Software developer", "employer": "Andela", "start": "2021-01", "current": True},
    )
    services.choose_destination(candidate, "GB")
    suggestions = services.suggest_occupations(candidate)
    assert suggestions[0]["system"] == "soc2020"
    assert suggestions[0]["code"] == "2134"
    assert suggestions[0]["matched_title"] == "Software developer"


def test_choosing_an_occupation_maps_it_through_the_crosswalks(candidate, occupations):
    occupation = services.set_occupation(candidate, "soc2020", "2134")
    assert occupation.mapped == {"isco08": ["2512"]}
    services.set_occupation(candidate, "isco08", "2120")
    assert candidate.occupations.filter(is_primary=True).get().mapped == {"soc2020": ["2433"]}
    with pytest.raises(OccupationCode.DoesNotExist):
        services.set_occupation(candidate, "isco08", "9999")


# --- The rules engine's input ------------------------------------------------------------


def test_months_of_experience_count_overlaps_once():
    roles = [
        {"start": "2020-01", "end": "2020-12"},
        {"start": "2020-07", "end": "2021-06"},  # six months overlap
        {"start": "2022", "end": "2022"},  # a year given only as a year
    ]
    assert services.months_of_experience(roles, date(2026, 9, 23)) == 18 + 12
    assert services.months_of_experience([{"start": "2026-01", "current": True}], date(2026, 9, 23)) == 9


def test_the_confirmed_profile_is_complete_and_versioned(candidate, occupations):
    services.save_questionnaire(candidate, {"nationality": "NG", "date_of_birth": date(1999, 5, 1)})
    services.add_fact(candidate, "test_score", {"test": "IELTS", "overall": "7.5"})
    services.choose_destination(candidate, "GB")
    services.set_occupation(candidate, "soc2020", "2134")
    profile = services.confirmed_profile(candidate)
    assert profile["destination"] == "GB"
    assert profile["questionnaire"]["nationality"] == "NG"
    assert profile["questionnaire"]["age"] == services.age_on(date(1999, 5, 1))
    assert profile["test_scores"][0]["overall"] == "7.5"
    assert profile["occupation"]["code"] == "2134"
    assert (
        profile["profile_version"] == Candidate.objects.get(pk=candidate.pk).profile_version == 4
    )  # four changes
