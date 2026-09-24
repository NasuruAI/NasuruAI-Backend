"""Many requests at once: one pack per candidate and profile, one schema per posting."""

import pytest
from django.contrib.auth import get_user_model
from jobs_support import make_feed, make_posting

from apps.answerpacks import extract, services
from apps.answerpacks.models import AnswerPack, FormField, FormSchema
from apps.candidates import services as candidate_services
from apps.jobs import services as job_services
from apps.jobs.models import Job

pytestmark = [pytest.mark.concurrency, pytest.mark.django_db(transaction=True)]


@pytest.fixture
def job():
    job_services.process_postings([make_posting(make_feed()).pk])
    return Job.objects.get()


def test_a_double_tap_is_one_pack(run_concurrently, job, settings):
    from django.core.management import call_command

    call_command("seed_plans")
    user = get_user_model().objects.create_user(email="c@example.com", password="pass-word-1234")
    candidate = candidate_services.get_or_create_candidate(user)
    results, errors = run_concurrently(lambda i: services.request_pack(candidate, job), 4)
    assert errors == [None] * 4
    assert sum(created for _, created in results) == 1
    assert AnswerPack.objects.count() == 1


def test_a_double_tapped_cv_is_one_document(run_concurrently):
    """No job on a general CV: the unique index treats the NULL job as equal."""
    from django.core.management import call_command

    from apps.answerpacks.models import GeneratedDocument

    call_command("seed_plans")
    user = get_user_model().objects.create_user(email="d@example.com", password="pass-word-1234")
    candidate = candidate_services.get_or_create_candidate(user)
    from apps.billing.models import Plan

    Plan.objects.filter(code="free").update(limits={"answer_pack": 3, "cv": 3, "coaching_session": 0})
    results, errors = run_concurrently(
        lambda i: services.request_document(candidate, kind="cv", country="GB"), 4
    )
    assert errors == [None] * 4
    assert sum(created for _, created in results) == 1
    assert GeneratedDocument.objects.count() == 1


def test_racing_schema_writes_keep_one_schema(run_concurrently, job):
    read = extract.ReadForm(
        status="ready",
        ats="greenhouse",
        extractor="greenhouse-api/1",
        fields=[
            {
                "key": "first_name",
                "label": "First Name",
                "field_type": "text",
                "required": True,
                "options": [],
                "help_text": "",
                "max_length": 255,
                "section": "Application",
                "category": "personal",
                "order": 0,
            },
        ],
    )
    _, errors = run_concurrently(lambda i: services.store_schema(job.pk, "v1", read), 4)
    assert errors == [None] * 4
    assert FormSchema.objects.count() == 1 and FormField.objects.count() == 1
