"""apps.jobs — dedup, the five checks, scoring, the company register, the sponsor-register import and fit."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.management import CommandError, call_command
from django.utils import timezone
from jobs_support import make_feed, make_posting, salary_rules, uk_register

from apps.candidates import services as candidate_services
from apps.ingestion import http as ingest_http
from apps.ingestion.models import Feed
from apps.ingestion.signals import postings_changed
from apps.jobs import checks, fit, registry, services
from apps.jobs.models import Employer, Job, JobCheck, JobSource, SponsorRegisterEntry
from apps.jobs.normalize import canonical_key, domain_of, normalize_name, normalize_title, same_organisation
from apps.taskq import api as taskq
from apps.taskq.models import TaskRun

pytestmark = pytest.mark.django_db


@pytest.fixture
def rules(make_staff):
    salary_rules(make_staff("approver@nasuru.com", can_research=True))


def build(*postings) -> list[Job]:
    """Postings → jobs → verified, the way the worker does it."""
    services.process_postings([p.pk for p in postings])
    taskq.drain()
    return list(Job.objects.order_by("created_at"))


def outcome(job, kind):
    return JobCheck.objects.get(job=job, kind=kind).outcome


# --- Normalising ---------------------------------------------------------------------------


def test_names_titles_and_domains_normalise_conservatively():
    assert normalize_name("ACME UK LIMITED") == normalize_name("Acme Ltd") == "acme"
    assert normalize_name("Müller & Söhne GmbH") == "muller and sohne"
    assert normalize_name("The Group Ltd") == "the group ltd"  # nothing left: keep the words
    assert (
        normalize_title("Softwareentwickler (m/w/d)")
        == normalize_title("Softwareentwickler m/w/d")
        == "softwareentwickler"
    )
    assert domain_of("https://www.Acme.com/jobs") == "acme.com"
    assert same_organisation("careers.acme.com", "acme.com")
    assert not same_organisation("acme-jobs.biz", "acme.com")
    assert canonical_key("Acme Ltd", "gb", "Data Analyst", "London") == canonical_key(
        "ACME LIMITED", "GB", "data analyst", "london"
    )
    assert canonical_key("Acme", "GB", "Data Analyst") != canonical_key("Acme", "DE", "Data Analyst")


# --- Postings become jobs ------------------------------------------------------------------


def test_a_poll_becomes_jobs_through_the_queue(rules):
    feed = make_feed()
    posting = make_posting(feed)
    postings_changed.send(sender=Feed, feed_id=feed.pk, created=[posting.pk], updated=[], closed=[])
    assert TaskRun.objects.filter(kind="jobs.process_postings").count() == 1
    taskq.drain()
    job = Job.objects.get()
    assert (job.title, job.country, job.employer.name) == ("Data Analyst", "GB", "Acme Ltd")
    assert job.checks.count() == 5 and job.trust_score is not None


def test_one_job_per_destination_and_none_for_other_countries(rules):
    feed = make_feed()
    build(
        make_posting(feed, "1", countries=["GB", "DE"]),
        make_posting(feed, "2", title="Chef", countries=["FR"]),
    )
    assert sorted(Job.objects.values_list("country", flat=True)) == ["DE", "GB"]
    assert Employer.objects.count() == 2  # one per country


def test_the_feed_country_hint_places_a_posting_without_one(rules):
    feed = make_feed("adzuna", "gb-data", country_hint="gb", params={"what": "data"})
    build(make_posting(feed, "1", countries=[]))
    assert Job.objects.get().country == "GB"


def test_the_same_role_on_two_feeds_is_one_job_open_until_both_close(rules):
    greenhouse = make_posting(make_feed(), "1")
    adzuna = make_posting(
        make_feed("adzuna", "gb-data", params={"what": "data"}), "a1", company="ACME LIMITED"
    )
    [job] = build(greenhouse, adzuna)
    assert JobSource.objects.filter(job=job).count() == 2

    greenhouse.closed_at = timezone.now()
    greenhouse.save()
    build(greenhouse)
    job.refresh_from_db()
    assert job.closed_at is None

    adzuna.closed_at = timezone.now()
    adzuna.save()
    build(adzuna)
    job.refresh_from_db()
    assert job.closed_at is not None and not job.visible


def test_a_stated_salary_beats_an_estimate(rules):
    stated = make_posting(make_feed(), "1", salary_min=Decimal("45000"))
    estimate = make_posting(
        make_feed("adzuna", "s", params={"x": 1}), "a", salary_min=Decimal("30000"), salary_is_estimate=True
    )
    build(stated, estimate)
    job = Job.objects.get()
    assert (job.salary_min, job.salary_is_estimate) == (Decimal("45000.00"), False)


# --- The checks and the score ------------------------------------------------------------------


def test_a_licensed_sponsor_on_its_own_board_paying_enough_scores_high(rules):
    uk_register("ACME LIMITED")
    [job] = build(make_posting(make_feed()))
    assert (job.trust_score, job.trust_band, job.visible) == (100, "high", True)
    sponsor = JobCheck.objects.get(job=job, kind="can_sponsor")
    assert "Worker (A rating)" in sponsor.evidence and sponsor.source_url.startswith("https://www.gov.uk/")
    assert (
        "meets the Skilled Worker visa threshold of 41,700"
        in JobCheck.objects.get(job=job, kind="salary_threshold").evidence
    )


def test_not_on_the_register_fails_the_sponsor_check_and_drops_to_caution(rules):
    uk_register("Someone Else Ltd")
    [job] = build(make_posting(make_feed()))
    assert outcome(job, "can_sponsor") == "fail"
    assert (job.trust_score, job.trust_band, job.visible) == (57, "caution", False)  # 12 + 0 + 20 + 10 + 15


def test_a_register_never_imported_or_stale_is_unknown_not_fail(rules):
    [job] = build(make_posting(make_feed()))
    assert outcome(job, "can_sponsor") == "unknown"
    assert (job.trust_score, job.visible) == (72, True)  # 12 + 15 + 20 + 10 + 15

    uk_register("ACME LIMITED")
    SponsorRegisterEntry.objects.update(recheck_after=timezone.now() - timedelta(days=1))
    services.store_checks(job.pk)
    assert outcome(job, "can_sponsor") == "unknown"


def test_a_sponsor_licensed_only_for_other_routes_is_unknown(rules):
    uk_register("Acme", routes=["Global Business Mobility: Senior or Specialist Worker"])
    [job] = build(make_posting(make_feed()))
    assert outcome(job, "can_sponsor") == "unknown"


def test_scam_flags_cap_the_score_whatever_else_passes(rules):
    uk_register("Acme")
    text = "Great role! Pay a processing fee of $200 and send your CV to acme.hr@gmail.com or WhatsApp us."
    [job] = build(make_posting(make_feed(), description_text=text))
    evidence = JobCheck.objects.get(job=job, kind="scam_flags").evidence
    assert "asks for a fee" in evidence and "WhatsApp" in evidence and "free email" in evidence
    assert (job.trust_score, job.trust_band, job.visible) == (20, "hidden", False)


def test_a_dissolved_company_caps_the_score(rules):
    uk_register("Acme")
    feed = make_feed()
    services.process_postings([make_posting(feed).pk])
    Employer.objects.update(registry_status="inactive")
    taskq.drain()
    job = Job.objects.get()
    assert outcome(job, "company_real") == "fail"
    assert job.trust_score == 30 and not job.visible


def test_germany_needs_no_licence_and_monthly_salaries_are_annualised(rules):
    posting = make_posting(
        make_feed(),
        countries=["DE"],
        location_text="Berlin",
        salary_min=Decimal("4500"),
        salary_currency="EUR",
        salary_period="month",
    )
    [job] = build(posting)
    assert outcome(job, "can_sponsor") == "pass"
    assert outcome(job, "salary_threshold") == "pass"  # 54,000 ≥ 50,700


@pytest.mark.parametrize(
    ("salary", "extra", "expected"),
    [
        (Decimal("36000"), {}, "unknown"),  # between the new-entrant and general rates
        (Decimal("30000"), {}, "fail"),
        (Decimal("90000"), {"salary_is_estimate": True}, "unknown"),
        (Decimal("90000"), {"salary_currency": "USD"}, "unknown"),
        (None, {}, "unknown"),
    ],
)
def test_the_salary_check_is_only_sure_when_the_posting_is(rules, salary, extra, expected):
    [job] = build(make_posting(make_feed(), salary_min=salary, **extra))
    assert outcome(job, "salary_threshold") == expected


def test_the_apply_link_is_compared_with_the_employer_domain(rules):
    feed = make_feed("adzuna", "gb", params={"what": "x"})
    [job] = build(make_posting(feed, apply_url="https://jobs-acme.biz/apply"))
    assert outcome(job, "on_employer_site") == "unknown"
    Employer.objects.update(domain="acme.com")
    services.store_checks(job.pk)
    assert outcome(job, "on_employer_site") == "fail"
    Job.objects.update(apply_domain="careers.acme.com")
    services.store_checks(job.pk)
    assert outcome(job, "on_employer_site") == "pass"


def test_bands_and_caps():
    results = [checks.Result(kind, "pass", "") for kind in checks.WEIGHTS]
    assert checks.score(results) == 100
    results[-1] = checks.Result("scam_flags", "fail", "")
    assert checks.score(results) == 20
    assert [checks.band(n) for n in (80, 79, 60, 59, 40, 39)] == [
        "high",
        "verified",
        "verified",
        "caution",
        "caution",
        "hidden",
    ]


def test_verification_is_rerun_without_duplicating_checks(rules):
    [job] = build(make_posting(make_feed()))
    services.store_checks(job.pk)
    services.store_checks(job.pk)
    assert job.checks.count() == 5


# --- Companies House ------------------------------------------------------------------------------


@pytest.fixture
def companies_house(settings, monkeypatch):
    settings.COMPANIES_HOUSE_API_KEY = "test-key"
    calls = []
    answer = {
        "status": 200,
        "calls": calls,
        "body": {
            "items": [
                {"title": "ACME LIMITED", "company_number": "01234567", "company_status": "active"},
                {"title": "ACME HOLDINGS PLC", "company_number": "07654321", "company_status": "dissolved"},
            ]
        },
    }

    def search(query, api_key, timeout):
        calls.append(query)
        return answer["status"], answer["body"]

    monkeypatch.setattr(registry, "http_search", search)
    return answer


def test_an_active_company_on_the_register_passes(rules, companies_house):
    [job] = build(make_posting(make_feed()))
    assert outcome(job, "company_real") == "pass"
    assert "01234567" in JobCheck.objects.get(job=job, kind="company_real").evidence
    services.enqueue_verify(job.pk)
    taskq.drain()
    assert len(companies_house["calls"]) == 1  # not asked again within 30 days


def test_no_key_means_no_lookup(rules, companies_house, settings):
    settings.COMPANIES_HOUSE_API_KEY = ""
    [job] = build(make_posting(make_feed()))
    assert companies_house["calls"] == [] and outcome(job, "company_real") == "unknown"


def test_a_register_outage_retries_then_verifies_anyway(rules, companies_house, monkeypatch):
    def down(query, api_key, timeout):
        raise ingest_http.SourceFailed("down")

    monkeypatch.setattr(registry, "http_search", down)
    services.process_postings([make_posting(make_feed()).pk])
    task = TaskRun.objects.get(kind="jobs.verify")
    TaskRun.objects.filter(pk=task.pk).update(attempts=task.max_attempts - 1)
    taskq.drain()
    job = Job.objects.get()
    assert job.trust_score is not None and outcome(job, "company_real") == "unknown"


def test_the_lookup_matches_names_not_search_ranking(settings, companies_house):
    companies_house["body"] = {"items": [{"title": "ACME ROCKETS LTD", "company_status": "active"}]}
    assert registry.lookup("Acme", "GB").status == "not_found"
    assert registry.lookup("Acme", "DE") is None


# --- The sponsor-register import ------------------------------------------------------------------


def test_import_merges_routes_replaces_the_register_and_rechecks_jobs(rules, tmp_path):
    [job] = build(make_posting(make_feed()))
    assert outcome(job, "can_sponsor") == "unknown"
    csv = tmp_path / "register.csv"
    csv.write_text(
        "Organisation Name,Town/City,County,Type & Rating,Route\n"
        "ACME LIMITED,London,,Worker (A rating),Skilled Worker\n"
        "ACME LIMITED,London,,Worker (A rating),Scale-up\n"
        "Other Co Ltd,Leeds,,Worker (A rating),Skilled Worker\n",
        encoding="utf-8",
    )
    url = "https://www.gov.uk/government/publications/register-of-licensed-sponsors-workers"
    call_command(
        "import_sponsor_register", "--register", "uk_workers", "--file", str(csv), "--source-url", url
    )
    acme = SponsorRegisterEntry.objects.get(normalized_name="acme")
    assert acme.routes == ["Skilled Worker", "Scale-up"] and SponsorRegisterEntry.objects.count() == 2
    taskq.drain()
    assert outcome(job, "can_sponsor") == "pass"

    csv.write_text(
        "Organisation Name,Town/City,County,Type & Rating,Route\nOther Co Ltd,Leeds,,,Skilled Worker\n",
        encoding="utf-8",
    )
    call_command(
        "import_sponsor_register", "--register", "uk_workers", "--file", str(csv), "--source-url", url
    )
    assert list(SponsorRegisterEntry.objects.values_list("normalized_name", flat=True)) == ["other"]
    taskq.drain()
    assert outcome(job, "can_sponsor") == "fail"


def test_import_refuses_an_empty_file_or_the_wrong_columns(tmp_path):
    csv = tmp_path / "r.csv"
    csv.write_text("Organisation Name,Route\n", encoding="utf-8")
    with pytest.raises(CommandError, match="no rows"):
        call_command(
            "import_sponsor_register",
            "--register",
            "uk_workers",
            "--file",
            str(csv),
            "--source-url",
            "https://x.gov/r",
        )
    csv.write_text("Company\nAcme\n", encoding="utf-8")
    with pytest.raises(CommandError, match="Organisation Name"):
        call_command(
            "import_sponsor_register",
            "--register",
            "uk_workers",
            "--file",
            str(csv),
            "--source-url",
            "https://x.gov/r",
        )


# --- Fit --------------------------------------------------------------------------------------


def job_for_fit(**fields):
    employer, _ = Employer.objects.get_or_create(
        name="Acme", normalized_name="acme", country=fields.get("country", "GB")
    )
    now = timezone.now()
    defaults = {
        "title": "Data Analyst",
        "country": "GB",
        "description_text": "SQL, Python and Tableau.",
        "first_seen_at": now,
        "last_seen_at": now,
    }
    defaults.update(fields)
    defaults["normalized_title"] = normalize_title(defaults["title"])
    return Job.objects.create(canonical_key=uuid.uuid4().hex, employer=employer, **defaults)


def profile(**extra):
    base = {
        "work": [{"title": "Data Analyst", "skills": ["Excel"]}],
        "skills": ["SQL", "Python", "Power BI"],
        "languages": [],
        "occupation": None,
    }
    return fit.Profile.from_confirmed(base | extra)


def test_fit_explains_itself():
    result = fit.compute(job_for_fit(), profile())
    assert result.score == 45 + round(40 * 2 / 6) + 7
    assert result.reasons[0] == "Close to your experience as data analyst."
    assert result.reasons[1] == "Asks for 2 of your skills: python, sql."
    assert "not known" in result.reasons[2]


def test_fit_with_an_empty_profile_asks_for_more_rather_than_guessing():
    result = fit.compute(job_for_fit(), fit.Profile.from_confirmed({}))
    assert "Add your work history" in result.reasons[0] and "Add your skills" in result.reasons[1]


def test_german_required_jobs_are_left_out_below_b2():
    job = job_for_fit(
        country="DE", description_text="Wir suchen dich! Sehr gute Deutschkenntnisse (C1) erforderlich."
    )
    assert fit.compute(job, profile()).excluded == "german"
    assert fit.compute(job, profile(languages=[{"language": "German", "level": "B2"}])).excluded == ""
    english = job_for_fit(
        country="DE", title="Backend Engineer", description_text="Our working language is English."
    )
    assert fit.compute(english, profile()).excluded == ""


def test_a_posting_written_in_german_counts_as_requiring_german():
    text = (
        "Wir sind ein junges Team und suchen für unsere Abteilung eine engagierte Person, die mit uns wächst. "
        "Du arbeitest eng mit der Produktentwicklung und dem Vertrieb zusammen und bist für die Auswertung "
        "der Daten verantwortlich. Wir bieten dir flexible Arbeitszeiten und ein tolles Team bei uns."
    )
    assert fit.requires_german(job_for_fit(country="DE", description_text=text))


def test_fit_reads_confirmed_facts_only(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.add_fact(candidate, "skill", {"name": "SQL"})
    candidate_services.add_fact(candidate, "language", {"language": "German", "level": "C1"})
    prepared = fit.Profile.from_confirmed(candidate_services.confirmed_profile(candidate))
    assert (prepared.skills, prepared.german_level) == (["sql"], 5)
