"""The job search filters, saved searches as alert rules, similar jobs, apply
clicks, the fit breakdown, saving an offer, and the job-offer guide (web.md §7)."""

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from django.utils import timezone
from jobs_support import make_feed, make_posting, salary_rules, uk_register

from apps.candidates import services as candidate_services
from apps.candidates import vault
from apps.jobs import alerts, fit, services
from apps.jobs.models import Employer, Job, JobAlertSent, JobApplyClick, JobSearch, OfferCheck
from apps.jobs.normalize import normalize_title
from apps.taskq import api as taskq

pytestmark = pytest.mark.django_db

BASE = "/api/ai/v1"


@pytest.fixture
def board(make_staff):
    """GB: two analysts (London, a remote one in Manchester paying under the
    threshold and posted three weeks ago), an engineer who needs German, and a
    caution job from an unlicensed employer. DE: an English-speaking analyst."""
    salary_rules(make_staff("approver@nasuru.com", can_research=True))
    uk_register("Acme")
    feed = make_feed()
    postings = [
        make_posting(feed, "1", title="Data Analyst"),
        make_posting(
            feed,
            "2",
            title="Data Analyst",
            location_text="Manchester, United Kingdom",
            remote=True,
            salary_min=Decimal("30000"),
            posted_at=timezone.now() - timedelta(days=21),
        ),
        make_posting(
            feed,
            "3",
            title="Data Engineer",
            description_text="SQL and Python. Fluent German is required for this role.",
        ),
        make_posting(feed, "4", title="Data Analyst", company="Nobody Ltd"),
        make_posting(
            feed,
            "5",
            title="Data Analyst",
            countries=["DE"],
            location_text="Berlin",
            description_text="Our working language is English. SQL and Python.",
            salary_min=Decimal("60000"),
            salary_currency="EUR",
        ),
    ]
    services.process_postings([p.pk for p in postings])
    taskq.drain()
    return Job.objects.select_related("employer")


@pytest.fixture
def candidate(ai_user):
    candidate = candidate_services.get_or_create_candidate(ai_user)
    candidate_services.choose_destination(candidate, "GB")
    candidate_services.add_fact(
        candidate, "work", {"title": "Data Analyst", "employer": "Bank", "skills": ["SQL"]}
    )
    return candidate


def listed(client, **query):
    response = client.get(f"{BASE}/jobs/", query)
    assert response.status_code == 200, response.data
    return sorted((job["title"], job["location_text"]) for job in response.data["results"])


LONDON = ("Data Analyst", "London, United Kingdom")
MANCHESTER = ("Data Analyst", "Manchester, United Kingdom")
ENGINEER = ("Data Engineer", "London, United Kingdom")


# --- Filters -----------------------------------------------------------------------


def test_without_filters_every_verified_job_in_the_destination_is_listed(ai_client, candidate, board):
    assert listed(ai_client) == [LONDON, MANCHESTER, ENGINEER]


def test_city_remote_and_posting_age(ai_client, candidate, board):
    assert listed(ai_client, city="manchester") == [MANCHESTER]
    assert listed(ai_client, city=["Leeds", "Manchester"]) == [MANCHESTER]
    assert listed(ai_client, remote="true") == [MANCHESTER]
    assert listed(ai_client, posted_within=7) == [LONDON, ENGINEER]
    assert listed(ai_client, posted_within=30) == [LONDON, MANCHESTER, ENGINEER]


def test_salary_threshold_and_route_fit(ai_client, candidate, board):
    assert listed(ai_client, meets_salary_threshold="true") == [LONDON, ENGINEER]
    # A route whose salary rule the checks track needs the job to meet it.
    assert listed(ai_client, route="gb-skilled-worker") == [LONDON, ENGINEER]
    # Another country's route has nothing in this destination.
    assert listed(ai_client, route="de-blue-card") == []


def test_language_leaves_out_jobs_asking_for_german_and_says_so(ai_client, candidate, board):
    response = ai_client.get(f"{BASE}/jobs/", {"language": "english"})
    assert sorted(job["title"] for job in response.data["results"]) == ["Data Analyst", "Data Analyst"]
    assert response.data["not_shown"]["needs_german"] == 1
    assert "need German at B2" in response.data["explanation"]


def test_sponsor_evidence(ai_client, candidate, board):
    with_caution = {"include_caution": "true"}
    assert ("Data Analyst", "London, United Kingdom") in listed(ai_client, **with_caution)
    everything = ai_client.get(f"{BASE}/jobs/", with_caution).data["count"]
    confirmed = ai_client.get(f"{BASE}/jobs/", {**with_caution, "sponsor": "confirmed"}).data
    assert confirmed["count"] == everything - 1  # not Nobody Ltd
    assert "Nobody Ltd" not in {job["employer"] for job in confirmed["results"]}
    # Germany needs no licence: the check passes, but not from a register.
    germany = {"country": "DE"}
    assert listed(ai_client, **germany, sponsor="confirmed") == [("Data Analyst", "Berlin")]
    assert listed(ai_client, **germany, sponsor="register") == []


def test_bad_filters_are_refused(ai_client, candidate, board):
    for query in ({"route": "nowhere"}, {"language": "french"}, {"posted_within": "0"}, {"sponsor": "maybe"}):
        response = ai_client.get(f"{BASE}/jobs/", query)
        assert response.status_code == 400, query


# --- The fit breakdown ---------------------------------------------------------------


def test_fit_is_broken_down_factor_by_factor(ai_client, candidate, board):
    job = board.get(title="Data Analyst", location_text__startswith="London", employer__name="Acme Ltd")
    data = ai_client.get(f"{BASE}/jobs/{job.pk}/").data["fit"]
    assert [factor["key"] for factor in data["factors"]] == ["title", "skills", "salary"]
    assert [factor["max"] for factor in data["factors"]] == [45, 40, 15]
    assert sum(factor["points"] for factor in data["factors"]) == data["score"]
    assert all(factor["detail"] for factor in data["factors"]) and data["hard_filters"] == []


def test_the_german_hard_filter_is_reported_whether_it_passes_or_not():
    employer = Employer.objects.create(name="Acme", normalized_name="acme", country="DE")
    now = timezone.now()
    job = Job.objects.create(
        canonical_key="k",
        employer=employer,
        title="Data Analyst",
        normalized_title="data analyst",
        country="DE",
        description_text="Sehr gute Deutschkenntnisse (C1) erforderlich.",
        first_seen_at=now,
        last_seen_at=now,
    )
    below = fit.compute(job, fit.Profile.from_confirmed({}))
    assert below.excluded == "german" and below.hard_filters[0]["passed"] is False and below.factors == []
    fluent = fit.Profile.from_confirmed({"languages": [{"language": "German", "level": "C1"}]})
    above = fit.compute(job, fluent)
    assert above.hard_filters[0]["passed"] is True and len(above.factors) == 3


# --- Similar jobs and apply clicks -------------------------------------------------


def test_similar_jobs_are_close_titles_in_the_same_country_verified_only(ai_client, candidate, board):
    job = board.get(title="Data Analyst", location_text__startswith="London", employer__name="Acme Ltd")
    results = ai_client.get(f"{BASE}/jobs/{job.pk}/similar/").data["results"]
    ids = {result["id"] for result in results}
    assert str(job.pk) not in ids
    assert {(r["title"], r["location_text"]) for r in results} >= {MANCHESTER}
    assert all(result["country"] == "GB" and result["trust_band"] != "caution" for result in results)
    assert all("factors" in result["fit"] for result in results)


def test_an_apply_click_is_recorded_and_shown_on_the_job(ai_client, candidate, board):
    job = board.get(title="Data Analyst", location_text__startswith="London", employer__name="Acme Ltd")
    assert ai_client.get(f"{BASE}/jobs/{job.pk}/").data["last_apply_click"] is None
    response = ai_client.post(f"{BASE}/jobs/{job.pk}/apply/")
    assert response.status_code == 201 and response.data["apply_url"] == job.apply_url
    ai_client.post(f"{BASE}/jobs/{job.pk}/apply/")
    assert JobApplyClick.objects.filter(candidate=candidate, job=job).count() == 2
    assert ai_client.get(f"{BASE}/jobs/{job.pk}/").data["last_apply_click"] is not None
    hidden = board.get(employer__name="Nobody Ltd")
    Job.objects.filter(pk=hidden.pk).update(hidden_by_moderator=True)
    assert ai_client.post(f"{BASE}/jobs/{hidden.pk}/apply/").status_code == 404


# --- Saved searches ------------------------------------------------------------------


def test_saved_searches_keep_validated_filters(ai_client, candidate, board):
    body = {
        "name": " Remote analyst ",
        "filters": {"q": "analyst", "remote": True, "cities": [" Leeds ", ""]},
    }
    created = ai_client.post(f"{BASE}/me/job-searches/", body, format="json")
    assert created.status_code == 201, created.data
    assert created.data["name"] == "Remote analyst" and created.data["alerts"] is True
    assert created.data["filters"] == {
        "q": "analyst",
        "remote": True,
        "cities": ["Leeds"],
        "route": "",
        "meets_salary_threshold": False,
        "language": "any",
        "posted_within": None,
        "sponsor": "any",
    }
    search_id = created.data["id"]
    changed = ai_client.patch(f"{BASE}/me/job-searches/{search_id}/", {"alerts": False}, format="json")
    assert changed.data["alerts"] is False and changed.data["filters"]["remote"] is True
    bad = ai_client.post(
        f"{BASE}/me/job-searches/", {"name": "x", "filters": {"route": "nowhere"}}, format="json"
    )
    assert bad.status_code == 400
    assert [s["id"] for s in ai_client.get(f"{BASE}/me/job-searches/").data] == [search_id]
    assert ai_client.delete(f"{BASE}/me/job-searches/{search_id}/").status_code == 204
    assert not JobSearch.objects.exists()


def test_saved_searches_are_capped_and_private(ai_client, candidate, django_user_model):
    for n in range(JobSearch.MAX_PER_CANDIDATE):
        JobSearch.objects.create(candidate=candidate, name=f"s{n}")
    response = ai_client.post(f"{BASE}/me/job-searches/", {"name": "one more", "filters": {}}, format="json")
    assert response.status_code == 400 and response.data["code"] == "too_many_searches"

    other = candidate_services.get_or_create_candidate(
        django_user_model.objects.create_user(email="other@example.com", password="x")
    )
    theirs = JobSearch.objects.create(candidate=other, name="theirs")
    assert (
        ai_client.patch(f"{BASE}/me/job-searches/{theirs.pk}/", {"alerts": False}, format="json").status_code
        == 404
    )
    assert ai_client.delete(f"{BASE}/me/job-searches/{theirs.pk}/").status_code == 404


STRONG = "We need SQL, Python and Tableau every day."  # 3 of the candidate's skills


def alert_job(title, *, location="London", description=STRONG):
    employer, _ = Employer.objects.get_or_create(name="Acme", normalized_name="acme", country="GB")
    now = timezone.now()
    return Job.objects.create(
        canonical_key=uuid.uuid4().hex,
        employer=employer,
        title=title,
        normalized_title=normalize_title(title),
        country="GB",
        location_text=location,
        description_text=description,
        first_seen_at=now,
        last_seen_at=now,
        visible=True,
        trust_score=80,
    )


def test_alerts_follow_saved_searches_with_alerts_on(candidate):
    candidate_services.add_fact(
        candidate, "work", {"title": "Data Engineer", "employer": "Bank", "skills": []}
    )
    for skill in ("Python", "Tableau"):
        candidate_services.add_fact(candidate, "skill", {"name": skill})
    manchester = alert_job("Data Analyst", location="Manchester")
    alert_job("Data Analyst", location="London")
    german = alert_job(
        "Data Engineer", location="Manchester", description=f"{STRONG} Fluent German required."
    )
    alert_job("Data Engineer", location="London")
    JobSearch.objects.create(
        candidate=candidate, name="Manchester", filters={"cities": ["Manchester"], "language": "english"}
    )
    JobSearch.objects.create(candidate=candidate, name="Muted", filters={"q": "engineer"}, alerts=False)
    alerts.settings_for(candidate)
    today = timezone.localdate() - timedelta(days=5)

    assert alerts.digest(candidate, today) == 1
    assert list(JobAlertSent.objects.values_list("job_id", flat=True)) == [manchester.pk]
    assert german.pk not in set(JobAlertSent.objects.values_list("job_id", flat=True))


def test_without_saved_searches_alerts_keep_announcing_every_strong_match(candidate):
    for skill in ("Python", "Tableau"):
        candidate_services.add_fact(candidate, "skill", {"name": skill})
    alert_job("Data Analyst", location="Manchester")
    alert_job("Data Analyst", location="London")
    JobSearch.objects.create(candidate=candidate, name="Muted", filters={"q": "nurse"}, alerts=False)
    assert alerts.digest(candidate, timezone.localdate() - timedelta(days=5)) == 2


# --- Saving an offer, and the guide ---------------------------------------------------


def done_check(candidate, verdict=OfferCheck.Verdict.GENUINE, **fields):
    return OfferCheck.objects.create(
        candidate=candidate,
        status=OfferCheck.Status.DONE,
        verdict=verdict,
        extracted={"company_name": "Acme Ltd", "job_title": "Data Analyst"},
        **fields,
    )


def test_a_genuine_pasted_offer_is_saved_as_a_pdf_once(ai_client, candidate):
    check = done_check(candidate, text="Dear Ada,\n\nWe're pleased to offer you the role.\nKind regards")
    first = ai_client.post(f"{BASE}/checks/offers/{check.pk}/save/", {}, format="json")
    assert first.status_code == 201, first.data
    assert first.data["kind"] == "offer_letter" and first.data["content_type"] == "application/pdf"
    assert first.data["label"] == "Offer from Acme Ltd"
    again = ai_client.post(f"{BASE}/checks/offers/{check.pk}/save/", {}, format="json")
    assert again.status_code == 200 and again.data["id"] == first.data["id"]
    assert candidate.documents.count() == 1
    saved = ai_client.get(f"{BASE}/checks/offers/{check.pk}/").data["saved_document"]
    assert str(saved) == first.data["id"]


def test_an_uploaded_offer_is_saved_as_the_same_file(ai_client, candidate):
    content = b"%PDF-1.4\n% the offer\n"
    check = done_check(candidate, content_type="application/pdf")
    vault.save(check.file, "offer.pdf", candidate, content)
    check.save()
    response = ai_client.post(f"{BASE}/checks/offers/{check.pk}/save/", {}, format="json")
    assert response.status_code == 201, response.data
    document = candidate.documents.get()
    assert vault.read(document.file, candidate) == content


def test_offers_that_did_not_pass_need_keep_anyway(ai_client, candidate):
    scam = done_check(candidate, verdict=OfferCheck.Verdict.SCAM, text="Pay £450 for your CoS.")
    refused = ai_client.post(f"{BASE}/checks/offers/{scam.pk}/save/", {}, format="json")
    assert refused.status_code == 400 and refused.data["code"] == "offer_rejected"
    kept = ai_client.post(f"{BASE}/checks/offers/{scam.pk}/save/", {"keep_anyway": True}, format="json")
    assert kept.status_code == 201
    checking = OfferCheck.objects.create(candidate=candidate, text="…")
    assert ai_client.post(f"{BASE}/checks/offers/{checking.pk}/save/", {}, format="json").status_code == 400


def test_the_uk_guide_cites_gov_uk_and_other_countries_say_steps_are_not_written(client):
    uk = client.get(f"{BASE}/guide/job-offer/", {"country": "gb"})
    assert uk.status_code == 200 and uk.data["steps_written"] is True
    assert uk.data["checked_on"] and len(uk.data["steps"]) >= 4
    assert all(
        source["url"].startswith("https://www.gov.uk/")
        for step in uk.data["steps"]
        for source in step["sources"]
    )
    assert any("electronic record" in step["detail"] for step in uk.data["steps"])
    # A destination we haven't written yet gets the rules that hold everywhere.
    canada = client.get(f"{BASE}/guide/job-offer/", {"country": "CA"}).data
    assert canada["steps_written"] is False and canada["steps"] == [] and canada["rules"]
    assert canada["portals"] == []
    assert client.get(f"{BASE}/guide/job-offer/", {"country": "FR"}).status_code == 400


def test_the_germany_guide_covers_ausbildung_with_portals_to_find_real_training_places(client):
    germany = client.get(f"{BASE}/guide/job-offer/", {"country": "DE"})
    assert germany.status_code == 200 and germany.data["steps_written"] is True
    data = germany.data
    assert data["checked_on"] and len(data["steps"]) >= 4
    # Every step cites Make it in Germany, the official portal.
    assert all(
        source["url"].startswith("https://www.make-it-in-germany.com/")
        for step in data["steps"]
        for source in step["sources"]
    )
    # The route's own hook: a real Ausbildung pays you — you never pay for the place.
    assert any("never pay" in flag for flag in data["red_flags"])
    assert any("B2" in step["detail"] for step in data["steps"])
    # Candidates get sourced links to where real openings live, incl. the official
    # Bundesagentur für Arbeit training search.
    assert len(data["portals"]) >= 2
    assert any("arbeitsagentur.de" in portal["url"] for portal in data["portals"])
