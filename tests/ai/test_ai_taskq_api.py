"""/api/ai/v1/tasks/ — progress polling and cancellation."""

import json

import ai_task_kinds  # noqa: F401 - registers the test task kinds
import pytest
from rest_framework.test import APIClient

from apps.taskq import api
from apps.taskq.models import TaskRun
from apps.taskq.worker import execute

pytestmark = pytest.mark.django_db


def url(task_id, suffix=""):
    return f"/api/ai/v1/tasks/{task_id}/{suffix}"


def test_the_owner_sees_public_state_and_progress(ai_client, ai_user):
    enqueued = api.enqueue("test.progress", owner=ai_user)
    body = ai_client.get(url(enqueued.id)).json()
    assert body["state"] == "queued"
    assert body["result"] is None

    execute(enqueued.id)
    body = ai_client.get(url(enqueued.id)).json()
    assert body["state"] == "succeeded"
    assert body["progress"] == {"step": "reading", "done": 2}
    assert body["result"] == {"ok": True}


def test_internal_errors_are_not_exposed(ai_client, ai_user):
    enqueued = api.enqueue("test.permanent", owner=ai_user)
    execute(enqueued.id)
    body = ai_client.get(url(enqueued.id)).json()
    assert body["state"] == "failed"
    assert "error" not in body
    assert "cannot ever work" not in str(body)


def test_someone_elses_task_does_not_exist(ai_client, django_user_model):
    other = django_user_model.objects.create_user(email="other@example.com", password="pass-word-1234")
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=other)
    assert ai_client.get(url(enqueued.id)).status_code == 404
    assert ai_client.post(url(enqueued.id, "cancel/")).status_code == 404


def test_an_ownerless_task_is_not_visible(ai_client):
    enqueued = api.enqueue("test.effect", {"label": "x"})
    assert ai_client.get(url(enqueued.id)).status_code == 404


def test_polling_an_unchanged_task_costs_a_304(ai_client, ai_user):
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=ai_user)
    first = ai_client.get(url(enqueued.id))
    etag = first["ETag"]
    assert ai_client.get(url(enqueued.id), HTTP_IF_NONE_MATCH=etag).status_code == 304

    execute(enqueued.id)
    changed = ai_client.get(url(enqueued.id), HTTP_IF_NONE_MATCH=etag)
    assert changed.status_code == 200
    assert changed["ETag"] != etag


def test_the_owner_can_cancel_until_it_finishes(ai_client, ai_user):
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=ai_user)
    response = ai_client.post(url(enqueued.id, "cancel/"))
    assert response.status_code == 202
    assert response.json()["state"] == "cancelled"
    assert TaskRun.objects.get(pk=enqueued.id).state == TaskRun.State.CANCELLED

    done = api.enqueue("test.effect", {"label": "y"}, owner=ai_user)
    execute(done.id)
    conflict = ai_client.post(url(done.id, "cancel/"))
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "task_finished"


def test_anonymous_callers_are_refused(ai_user):
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=ai_user)
    assert APIClient().get(url(enqueued.id)).status_code == 401


def test_anonymous_callers_are_refused_by_the_events_stream(ai_user):
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=ai_user)
    assert APIClient().get(url(enqueued.id, "events/")).status_code == 401


def test_someone_elses_task_is_not_found_by_the_events_stream(ai_client, django_user_model):
    other = django_user_model.objects.create_user(email="other@example.com", password="pass-word-1234")
    enqueued = api.enqueue("test.effect", {"label": "x"}, owner=other)
    assert ai_client.get(url(enqueued.id, "events/")).status_code == 404


def test_the_events_stream_sends_the_task_frame_when_it_is_finished(ai_client, ai_user):
    enqueued = api.enqueue("test.progress", {"label": "x"}, owner=ai_user)
    execute(enqueued.id)

    response = ai_client.get(url(enqueued.id, "events/"))
    assert response.status_code == 200
    assert response["Content-Type"].startswith("text/event-stream")
    assert response["Cache-Control"] == "no-cache"

    frames = b"".join(response.streaming_content).decode()
    events = [frame for frame in frames.split("\n\n") if frame.strip()]
    assert len(events) == 1
    payload = json.loads(events[0].split("data: ", 1)[1].split("\n", 1)[0])
    assert payload["state"] == "succeeded"
    assert payload["progress"] == {"step": "reading", "done": 2}


@pytest.mark.django_db(transaction=True)
def test_the_events_stream_waits_for_a_later_state(ai_client, ai_user, run_concurrently):
    enqueued = api.enqueue("test.progress", {"label": "x"}, owner=ai_user)

    def consume(_index: int) -> str:
        response = ai_client.get(url(enqueued.id, "events/"))
        assert response.status_code == 200
        return b"".join(response.streaming_content).decode()

    def drive(_index: int) -> None:
        execute(enqueued.id)

    def run_one(i: int):
        if i == 0:
            return consume(i)
        return drive(i)

    results, errors = run_concurrently(run_one, 2)
    assert errors == [None, None]
    events = [frame for frame in results[0].split("\n\n") if frame.strip()]
    payload = json.loads(events[-1].split("data: ", 1)[1].split("\n", 1)[0])
    assert payload["state"] == "succeeded"
