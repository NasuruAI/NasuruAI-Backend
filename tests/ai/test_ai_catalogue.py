"""apps.catalogue — grade conversion, admissibility, cost in naira, flags,
scholarships, researcher editing and imports (M4-1–M4-5, US-401, US-403)."""

from datetime import date, timedelta
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone
from rest_framework.test import APIClient
from study_factories import make_programme, make_school

from apps.candidates import services as candidate_services
from apps.catalogue import grades
from apps.catalogue.models import Intake, Requirement, Scholarship
from apps.catalogue.signals import deadline_changed
from apps.pathways.models import RouteCost
from apps.rules.models import Route
from apps.schools.models import Programme, School
from apps.sources.models import FxRate, Source

pytestmark = pytest.mark.django_db
BASE = "/api/ai/v1"


@pytest.fixture
def source(db):
    return Source.objects.create(name="Official data", url="https://data.example.gov/", country="GB")


@pytest.fixture
def rates(source):
    FxRate.objects.create(source=source, base="GBP", rate=Decimal("2000"), as_of=date(2026, 9, 1))
    FxRate.objects.create(source=source, base="EUR", rate=Decimal("1700"), as_of=date(2026, 9, 1))


def study_route(country, source, costs):
    route = Route.objects.create(
        code=f"{country.lower()}-student", country=country, name="Student visa", family="study"
    )
    for category, label, amount, currency, per, quantity in costs:
        RouteCost.objects.create(
            route=route,
            category=category,
            label=label,
            amount=Decimal(amount),
            currency=currency,
            per=per,
            quantity=quantity,
            source=source,
        )
    return route


@pytest.fixture
def uk(source, rates):
    study_route(
        "GB",
        source,
        [
            ("visa_fee", "Student visa fee", "524", "GBP", "once", 1),
            ("health", "Immigration health surcharge", "776", "GBP", "year", 1),
            ("living", "Living costs", "1000", "GBP", "month", 1),
        ],
    )
    lse = make_school("Example University", "GB", city="London", licensed_student_sponsor=True)
    cheap = make_programme(
        lse,
        "MSc Data Science",
        level="master",
        subject="Data Science",
        duration_months=12,
        tuition_amount=Decimal("20000"),
        tuition_currency="GBP",
        post_study_work=True,
        source=source,
    )
    pricey = make_programme(
        lse,
        "MSc Business Analytics",
        level="master",
        subject="Analytics",
        duration_months=12,
        tuition_amount=Decimal("30000"),
        tuition_currency="GBP",
        source=source,
    )
    elite = make_programme(
        lse,
        "MSc Mathematics",
        level="master",
        subject="Mathematics",
        duration_months=12,
        tuition_amount=Decimal("15000"),
        tuition_currency="GBP",
        source=source,
    )
    for programme in (cheap, pricey, elite):
        Requirement.objects.create(
            programme=programme, kind="prior_level", value="bachelor", text="A bachelor's degree"
        )
        Requirement.objects.create(
            programme=programme, kind="english_test", value={"IELTS": 6.5}, text="IELTS 6.5 overall"
        )
    Requirement.objects.create(
        programme=cheap, kind="uk_class", value="2:1", text="Upper second or equivalent"
    )
    Requirement.objects.create(programme=pricey, kind="uk_class", value="2:2", text="Lower second")
    Requirement.objects.create(programme=elite, kind="uk_class", value="first", text="First-class honours")
    Intake.objects.create(programme=cheap, starts_on=date(2027, 9, 20), deadline=date(2027, 6, 30))
    return {"cheap": cheap, "pricey": pricey, "elite": elite, "institution": lse}


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate,
        "education",
        {
            "qualification": "B.Sc. Computer Science",
            "level": "bachelor",
            "field": "Computer Science",
            "institution": "University of Lagos",
            "grade": "4.21/5.00",
        },
    )
    candidate_services.add_fact(candidate, "test_score", {"test": "IELTS", "overall": "7.0"})
    questionnaire = candidate_services.get_questionnaire(candidate)
    questionnaire.nationality = "NG"
    questionnaire.save()
    return candidate


def titles(response):
    return [row["name"] for row in response.data["results"]]


# --- Grades -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "uk_class", "german"),
    [
        ("4.21/5.00", "2:1", "1.6"),
        ("4.60/5", "first", "1.3"),
        ("Second Class Upper", "2:1", "2.1"),
        ("Second Class (Lower Division)", "2:2", "3.0"),
        ("3.21/4.00", None, "1.8"),  # a 4-point scale gives a German grade but no NUC class
        ("B.Sc 2.1", "2:1", "2.1"),
        ("Distinction", None, None),
        ("", None, None),
    ],
)
def test_grades_convert_with_working(text, uk_class, german):
    converted = grades.convert(text)
    assert converted.uk_class == uk_class
    assert (str(converted.german_grade) if converted.german_grade is not None else None) == german
    assert converted.working


def test_the_bavarian_formula_is_clamped():
    assert grades.bavarian(Decimal("5"), Decimal("5"), Decimal("1")) == Decimal("1.0")
    assert grades.bavarian(Decimal("0.5"), Decimal("5"), Decimal("1")) == Decimal("4.0")


# --- Search -----------------------------------------------------------------------------------


def test_only_programmes_i_can_get_into_sorted_by_total_cost(ai_client, candidate, uk):
    response = ai_client.get(f"{BASE}/study/programmes/")
    assert response.status_code == 200
    assert titles(response) == ["MSc Data Science", "MSc Business Analytics"]  # MSc Mathematics needs a First
    assert response.data["not_shown"] == {"not_admissible": 1}
    assert response.data["your_grade"]["uk_class"] == "2:1"
    cost = response.data["results"][0]["cost"]
    # 20,000 tuition + 524 visa + 776 health + 12 × 1,000 living = £33,300 × 2,000
    assert cost["spend_ngn"] == str(Decimal("33300") * 2000) and cost["complete"] is True
    assert {line["label"] for line in cost["lines"]} == {
        "Tuition",
        "Student visa fee",
        "Immigration health surcharge",
        "Living costs",
    }
    assert all(line["source_url"] for line in cost["lines"])

    everything = ai_client.get(f"{BASE}/study/programmes/", {"include_not_admissible": "true"})
    assert "MSc Mathematics" in titles(everything)


def test_each_result_carries_flags_intake_and_source(ai_client, candidate, uk):
    top = ai_client.get(f"{BASE}/study/programmes/").data["results"][0]
    assert top["flags"]["licensed_student_sponsor"] is True and top["flags"]["post_study_work"] is True
    assert top["flags"]["pgwp_eligible"] is None  # a Canadian flag, not asked of a UK course
    assert top["next_intake"] == {"starts_on": "2027-09-20", "deadline": "2027-06-30", "note": ""}
    assert top["source"]["url"] == "https://data.example.gov/"
    assert top["german_level"] == ""  # a UK course has no German-level gate


def test_detail_explains_every_requirement(ai_client, candidate, uk):
    data = ai_client.get(f"{BASE}/study/programmes/{uk['elite'].pk}/").data
    assert data["admissibility"] == "not_admissible"
    by_kind = {check["kind"]: check for check in data["admissibility_checks"]}
    assert by_kind["uk_class"]["outcome"] == "fail" and "Upper second" in by_kind["uk_class"]["detail"]
    assert by_kind["english_test"]["outcome"] == "pass"


def test_missing_facts_make_it_maybe_not_rejected(ai_client, candidate, uk):
    candidate.facts.filter(kind="test_score").delete()
    rows = ai_client.get(f"{BASE}/study/programmes/").data["results"]
    assert {row["admissibility"] for row in rows} == {"maybe"}


def test_germany_counts_semesters_and_keeps_the_blocked_account_apart(ai_client, candidate, source, rates):
    candidate_services.choose_destination(candidate, "DE")
    study_route(
        "DE",
        source,
        [
            ("visa_fee", "National visa", "75", "EUR", "once", 1),
            ("living", "Living costs", "992", "EUR", "month", 1),
            ("proof_of_funds", "Blocked account", "11904", "EUR", "once", 1),
        ],
    )
    tum = make_school("Example TU", "DE")
    programme = make_programme(
        tum,
        "M.Sc. Informatics",
        level="master",
        duration_months=24,
        tuition_amount=Decimal("150"),
        tuition_currency="EUR",
        tuition_period="semester",
        language="en",
        source=source,
    )
    Requirement.objects.create(
        programme=programme, kind="german_grade", value=2.5, text="Grade 2.5 or better"
    )
    row = ai_client.get(f"{BASE}/study/programmes/").data["results"][0]
    assert row["admissibility"] == "admissible"  # 4.21/5 converts to 1.6
    cost = row["cost"]
    # 4 semesters × 150 + 75 + 24 × 992 = €24,483
    assert Decimal(cost["spend_ngn"]) == Decimal("24483") * 1700
    assert Decimal(cost["proof_of_funds_ngn"]) == Decimal("11904") * 1700


def test_incomplete_costs_say_what_is_missing_and_sort_last(ai_client, candidate, uk, source):
    unknown = make_programme(
        uk["institution"],
        "MSc Unknown Fees",
        level="master",
        duration_months=12,
        source=source,
    )
    Requirement.objects.create(programme=unknown, kind="prior_level", value="bachelor", text="A degree")
    rows = ai_client.get(f"{BASE}/study/programmes/").data["results"]
    assert rows[-1]["name"] == "MSc Unknown Fees"
    assert rows[-1]["cost"]["complete"] is False and "tuition" in rows[-1]["cost"]["missing"]


def test_automatic_awards_lower_the_sorted_cost_competitive_ones_are_only_listed(
    ai_client, candidate, uk, source
):
    Scholarship.objects.create(
        name="International Merit Award",
        provider="Example University",
        countries=["GB"],
        levels=["master"],
        nationalities=["*"],
        institution=uk["institution"],
        automatic=True,
        value_amount=Decimal("12000"),
        value_currency="GBP",
        source=source,
    )
    Scholarship.objects.create(
        name="Chevening Scholarships",
        provider="FCDO",
        countries=["GB"],
        levels=["master"],
        nationalities=["NG"],
        covers_full_tuition=True,
        source=source,
    )
    rows = ai_client.get(f"{BASE}/study/programmes/").data["results"]
    assert [row["name"] for row in rows] == ["MSc Data Science", "MSc Business Analytics"]
    cost = rows[1]["cost"]
    assert Decimal(cost["after_scholarships_ngn"]) == Decimal(cost["spend_ngn"]) - 12000 * 2000
    assert [award["name"] for award in cost["competitive_scholarships"]] == ["Chevening Scholarships"]
    by_price = ai_client.get(f"{BASE}/study/programmes/", {"sort": "cost"}).data["results"]
    assert [row["name"] for row in by_price] == ["MSc Data Science", "MSc Business Analytics"]


def test_search_needs_a_destination(ai_user):
    client = APIClient()
    client.force_authenticate(ai_user)
    assert client.get(f"{BASE}/study/programmes/").data["code"] == "no_destination"


def test_extra_filters_narrow_the_results(ai_client, candidate, uk):
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"subject": "Analytics"})) == [
        "MSc Business Analytics"
    ]
    assert (
        titles(ai_client.get(f"{BASE}/study/programmes/", {"subject": "Mathematics"})) == []
    )  # not admissible
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"city": "London"})) == [
        "MSc Data Science",
        "MSc Business Analytics",
    ]
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"city": "Berlin"})) == []
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"post_study_work": "true"})) == [
        "MSc Data Science"
    ]

    # MSc Data Science totals £33,300 (₦66.6m); MSc Business Analytics totals £43,300 (₦86.6m).
    cheap_only = ai_client.get(f"{BASE}/study/programmes/", {"tuition_max": "70000000"})
    assert titles(cheap_only) == ["MSc Data Science"]

    intake = uk["cheap"].study_intakes.get()
    within = ai_client.get(
        f"{BASE}/study/programmes/", {"intake_within": (intake.deadline - timezone.localdate()).days}
    )
    assert titles(within) == ["MSc Data Science"]
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"intake_within": 1})) == []


def test_has_scholarships_filter(ai_client, candidate, uk, source):
    assert titles(ai_client.get(f"{BASE}/study/programmes/", {"has_scholarships": "true"})) == []
    Scholarship.objects.create(
        name="Merit Award",
        provider="Example University",
        countries=["GB"],
        levels=["master"],
        nationalities=["*"],
        institution=uk["institution"],
        automatic=True,
        value_amount=Decimal("5000"),
        value_currency="GBP",
        source=source,
    )
    assert set(titles(ai_client.get(f"{BASE}/study/programmes/", {"has_scholarships": "true"}))) == {
        "MSc Data Science",
        "MSc Business Analytics",
    }


# --- Scholarships -----------------------------------------------------------------------------


def test_scholarships_are_filtered_by_nationality_level_and_deadline(ai_client, candidate, source):
    def make(name, **extra):
        fields = {
            "provider": "P",
            "countries": ["GB"],
            "levels": ["master"],
            "nationalities": ["NG"],
            "source": source,
        }
        return Scholarship.objects.create(name=name, **{**fields, **extra})

    make("For Nigerians", return_home_required=True, awards_count=50)
    make("Kenyans only", nationalities=["KE"])
    make("PhD only", levels=["doctorate"])
    make("Closed", deadline=timezone.localdate() - timedelta(days=1))
    make("Excludes Nigerians", nationalities=["*"], excluded_nationalities=["NG"])
    rows = ai_client.get(f"{BASE}/study/scholarships/", {"country": "GB", "level": "master"}).data
    assert [row["name"] for row in rows] == ["For Nigerians"]
    assert rows[0]["return_home_required"] is True and rows[0]["awards_count"] == 50 and rows[0]["source_url"]


def test_seeded_scholarships_are_unverified_and_never_overwrite_edits(source):
    call_command("seed_scholarships")
    chevening = Scholarship.objects.get(name="Chevening Scholarships")
    assert chevening.is_stale and chevening.value_text == "" and chevening.return_home_required is True
    Scholarship.objects.filter(pk=chevening.pk).update(value_text="Full tuition and a monthly stipend")
    call_command("seed_scholarships")
    assert Scholarship.objects.get(pk=chevening.pk).value_text == "Full tuition and a monthly stipend"
    assert Scholarship.objects.count() == 9


def test_scholarship_detail_explains_eligibility(ai_client, candidate, source):
    open_award = Scholarship.objects.create(
        name="For Nigerians",
        provider="P",
        countries=["GB"],
        levels=["master"],
        nationalities=["NG"],
        source=source,
    )
    data = ai_client.get(f"{BASE}/study/scholarships/{open_award.pk}/", {"level": "master"}).data
    assert data["status"] == "eligible"
    by_kind = {check["kind"]: check for check in data["checks"]}
    assert by_kind["nationality"]["outcome"] == "pass"
    assert by_kind["country"]["outcome"] == "pass"
    assert by_kind["level"]["outcome"] == "pass"
    assert by_kind["deadline"]["outcome"] == "pass"

    closed = Scholarship.objects.create(
        name="Kenyans only",
        provider="P",
        countries=["GB"],
        levels=["doctorate"],
        nationalities=["KE"],
        deadline=timezone.localdate() - timedelta(days=1),
        source=source,
    )
    data = ai_client.get(f"{BASE}/study/scholarships/{closed.pk}/", {"level": "master"}).data
    assert data["status"] == "not_eligible"
    by_kind = {check["kind"]: check for check in data["checks"]}
    assert by_kind["nationality"]["outcome"] == "fail"
    assert by_kind["level"]["outcome"] == "fail"
    assert by_kind["deadline"]["outcome"] == "fail"


def test_scholarship_detail_is_unknown_without_a_nationality_on_file(ai_client, ai_user, source):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    award = Scholarship.objects.create(
        name="For Nigerians", provider="P", countries=["GB"], nationalities=["NG"], source=source
    )
    data = ai_client.get(f"{BASE}/study/scholarships/{award.pk}/").data
    assert data["status"] == "maybe"
    assert next(c for c in data["checks"] if c["kind"] == "nationality")["outcome"] == "unknown"


def test_featured_scholarships_lead_the_eligible_list(ai_client, candidate, source):
    def make(name, **extra):
        fields = {
            "provider": "P",
            "countries": ["GB"],
            "levels": ["master"],
            "nationalities": ["NG"],
            "source": source,
        }
        return Scholarship.objects.create(name=name, **{**fields, **extra})

    make("Alpha Award")  # name-first by default
    make("Zebra Award", featured=True)
    rows = ai_client.get(f"{BASE}/study/scholarships/", {"country": "GB", "level": "master"}).data
    assert [row["name"] for row in rows] == ["Zebra Award", "Alpha Award"]
    assert rows[0]["featured"] is True and rows[1]["featured"] is False


def test_featured_endpoint_is_public_and_shows_only_open_general_featured_awards(source):
    institution = make_school("Example University", "GB")

    def make(name, **extra):
        return Scholarship.objects.create(
            name=name, provider="P", countries=["GB"], nationalities=["*"], source=source, **extra
        )

    make("Shown", featured=True)
    make("Open with deadline", featured=True, deadline=timezone.localdate() + timedelta(days=30))
    make("Not featured")
    make("Inactive", featured=True, is_active=False)
    make("Closed", featured=True, deadline=timezone.localdate() - timedelta(days=1))
    make("University award", featured=True, institution=institution)

    # No credentials — the home pop-up shows to anyone who lands on /ai.
    response = APIClient().get(f"{BASE}/study/scholarships/featured/")
    assert response.status_code == 200
    names = {row["name"] for row in response.data}
    assert names == {"Shown", "Open with deadline"}
    assert all(row["featured"] is True for row in response.data)


def test_my_grade_shows_the_working(ai_client, candidate):
    data = ai_client.get(f"{BASE}/me/grade/").data
    assert data["converted"]["german_grade"] == "1.6" and "Bavarian" not in data["converted"]["working"]
    assert "1 + 3 ×" in data["converted"]["working"] and data["converted"]["indicative"] is True


# --- Researchers and imports ------------------------------------------------------------------


def test_catalogue_editing_is_for_researchers(ai_client, researcher_client, uk, source):
    cheap = uk["cheap"]
    assert ai_client.get(f"{BASE}/staff/programmes/").status_code == 403
    listed = researcher_client.get(f"{BASE}/staff/programmes/", {"search": "Data Science"})
    assert listed.status_code == 200
    response = researcher_client.patch(
        f"{BASE}/staff/programmes/{cheap.pk}/",
        {"subject": "Data and AI", "pgwp_eligible": False, "name": "Renamed", "tuition_amount": "1"},
        format="json",
    )
    assert response.status_code == 200 and response.data["school"] == "Example University"
    cheap.refresh_from_db()
    # The study details are the researcher's; the programme itself stays the agency's.
    assert (cheap.subject, cheap.name, cheap.tuition_amount) == ("Data and AI", "MSc Data Science", 20000)
    # Programmes are created and removed in the agency's catalogue, not here.
    assert researcher_client.post(f"{BASE}/staff/programmes/", {}, format="json").status_code == 405
    assert researcher_client.delete(f"{BASE}/staff/programmes/{cheap.pk}/").status_code == 405


def test_moving_a_deadline_is_announced_for_reminders(
    researcher_client, uk, django_capture_on_commit_callbacks
):
    heard = []
    deadline_changed.connect(
        lambda sender, **kw: heard.append((kw["old"], kw["new"])), weak=False, dispatch_uid="t"
    )
    try:
        intake = Intake.objects.get(programme=uk["cheap"])
        with django_capture_on_commit_callbacks(execute=True):
            response = researcher_client.patch(
                f"{BASE}/staff/intakes/{intake.pk}/", {"deadline": "2027-07-15"}, format="json"
            )
        assert response.status_code == 200
        with django_capture_on_commit_callbacks(execute=True):
            researcher_client.patch(
                f"{BASE}/staff/intakes/{intake.pk}/", {"deadline_note": "via UCAS"}, format="json"
            )
        bad = researcher_client.patch(
            f"{BASE}/staff/intakes/{intake.pk}/", {"deadline": "2028-01-01"}, format="json"
        )
        assert bad.status_code == 400
    finally:
        deadline_changed.disconnect(dispatch_uid="t")
    assert heard == [(date(2027, 6, 30), date(2027, 7, 15))]


def test_import_upserts_and_reports_bad_rows(tmp_path, source):
    institutions = tmp_path / "dli.csv"
    institutions.write_text(
        "name,city,dli_number\nExample College,Toronto,O19395677382\n,Nowhere,\n", encoding="utf-8"
    )
    call_command(
        "import_catalogue",
        "--kind",
        "institutions",
        "--country",
        "CA",
        "--file",
        str(institutions),
        "--source-url",
        "https://www.canada.ca/dli",
    )
    college = School.objects.get(country__iso_code="CA")
    assert (college.name, college.city, college.dli_number) == ("Example College", "Toronto", "O19395677382")

    programmes = tmp_path / "p.csv"
    programmes.write_text(
        "institution,country,name,level,duration_months,tuition_amount,tuition_currency,pgwp_eligible\n"
        'Example College,CA,Diploma in Data,diploma,24,"18,500",CAD,yes\n'
        "Example College,CA,Bad Level,phd,12,,,\n"
        "Unknown College,CA,Anything,master,12,,,\n",
        encoding="utf-8",
    )
    call_command(
        "import_catalogue",
        "--kind",
        "programmes",
        "--file",
        str(programmes),
        "--source-url",
        "https://www.canada.ca/dli",
    )
    programme = Programme.objects.get()
    assert (programme.tuition_amount, programme.pgwp_eligible) == (Decimal("18500.00"), True)
    assert (programme.school, programme.study_level, programme.is_stale) == (college, "diploma", False)
    call_command(
        "import_catalogue",
        "--kind",
        "programmes",
        "--file",
        str(programmes),
        "--source-url",
        "https://www.canada.ca/dli",
    )
    assert Programme.objects.count() == 1  # upserted, not duplicated
    with pytest.raises(CommandError):
        call_command(
            "import_catalogue",
            "--kind",
            "institutions",
            "--file",
            str(institutions),
            "--source-url",
            "https://x",
        )


def test_seed_vocational_programs_adds_the_nursing_ausbildung(db):
    """The curated Ausbildung set leads with nursing (recommended), paid, B2."""
    call_command("seed_vocational_programs")

    vocational = Programme.objects.filter(study_level=Programme.StudyLevel.VOCATIONAL)
    assert vocational.count() >= 6
    nursing = vocational.get(recommended=True)
    assert "Nursing" in nursing.name
    assert nursing.training_pay  # it is paid, not tuition
    assert nursing.tuition_amount == 0
    assert nursing.entry_requirements.get(kind=Requirement.Kind.GERMAN_LEVEL).value == "B2"
    assert nursing.study_intakes.exists()
    assert (nursing.language, nursing.school.country_code, nursing.school.kind) == ("de", "DE", "training")
    # Seeded stale until a researcher verifies the pay and levels.
    assert nursing.is_stale

    call_command("seed_vocational_programs")  # idempotent
    assert Programme.objects.filter(study_level="vocational", recommended=True).count() == 1
