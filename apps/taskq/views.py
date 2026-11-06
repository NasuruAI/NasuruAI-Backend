"""Task progress for the client that started the work (docs/nasuru-ai/mobile-app.md §4).

Long operations answer ``202 Accepted`` with a task id; the client waits on
``GET /tasks/{id}/events/`` (server-sent events) or polls
``GET /tasks/{id}/`` with an ETag. The two are the same data: the events stream
re-frames the status serializer frame by frame, and the polling endpoint stays
the fallback for older clients and reconnects. (The app itself - mobile - keeps
polling; web reads the stream.)
"""

import json
import time
from collections.abc import Iterator

from django.http import StreamingHttpResponse
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import api
from .models import TaskRun
from .serializers import TaskStatusSerializer

SSE_CONTENT_TYPE = "text/event-stream"
# Frames are cheap; the interval is only how often we ask Postgres for the next.
SSE_INTERVAL_SECONDS = 1.0
# A stream that never gets a terminal state must not hold a connection forever.
SSE_MAX_STREAM_SECONDS = 300
SSE_HEARTBEAT_SECONDS = 15


def _own_task(request, task_id):
    return TaskRun.objects.filter(pk=task_id, owner=request.user).first()


def _etag(task: TaskRun) -> str:
    return f'"{int(task.updated_at.timestamp() * 1_000_000)}-{task.state}"'


def _sse_frame(task: TaskRun) -> str:
    data = TaskStatusSerializer(task).data
    return f"event: task\nid: {task.id}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"


def _task_events(task_id, owner) -> Iterator[str]:
    task = TaskRun.objects.filter(pk=task_id, owner=owner).first()
    if task is None:
        # 404 semantics without re-reading the DB inside the view: the task is
        # gone (or never existed for this owner) before the stream opens.
        return
    deadline = time.monotonic() + SSE_MAX_STREAM_SECONDS
    next_heartbeat = time.monotonic() + SSE_HEARTBEAT_SECONDS
    while True:
        task = TaskRun.objects.filter(pk=task_id, owner=owner).first()
        if task is None:
            return
        yield _sse_frame(task)
        if task.is_finished or task.cancel_requested:
            return
        now = time.monotonic()
        if now >= deadline:
            return
        wait = min(SSE_INTERVAL_SECONDS, deadline - now, next_heartbeat - now)
        if wait > 0:
            time.sleep(wait)
        next_heartbeat = time.monotonic() + SSE_HEARTBEAT_SECONDS


class TaskStatusView(APIView):
    @extend_schema(responses={200: TaskStatusSerializer, 304: OpenApiResponse(description="Unchanged.")})
    def get(self, request, task_id):
        task = _own_task(request, task_id)
        if task is None:
            # 404, not 403: a task id that isn't yours doesn't exist for you.
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        etag = _etag(task)
        if request.headers.get("If-None-Match") == etag:
            response = Response(status=status.HTTP_304_NOT_MODIFIED)
        else:
            response = Response(TaskStatusSerializer(task).data)
        response["ETag"] = etag
        response["Cache-Control"] = "no-cache"
        return response


class TaskEventsView(APIView):
    """Server-sent events for one task the owner started (web.md §15).

    Same task, same ownership rules, same public shape as ``TaskStatusView``:
    the frame carries the public state, progress, result and timestamps. The
    stream holds the connection for the task's lifetime and closes itself on the
    terminal state; an abandoned stream is bounded by ``SSE_MAX_STREAM_SECONDS``.
    """

    @extend_schema(
        responses={
            200: TaskStatusSerializer,
            401: OpenApiResponse(description="Authentication required."),
            404: OpenApiResponse(description="Task not found."),
        }
    )
    def get(self, request, task_id):
        task = TaskRun.objects.filter(pk=task_id, owner=request.user).first()
        if task is None:
            # 404, not 403: a task id that isn't yours doesn't exist for you.
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        response = StreamingHttpResponse(_task_events(task_id, request.user), content_type=SSE_CONTENT_TYPE)
        response["Cache-Control"] = "no-cache"
        response["X-Accel-Buffering"] = "no"
        return response


class TaskCancelView(APIView):
    @extend_schema(
        request=None, responses={202: TaskStatusSerializer, 409: OpenApiResponse(description="Finished.")}
    )
    def post(self, request, task_id):
        task = _own_task(request, task_id)
        if task is None:
            return Response({"detail": "Not found.", "code": "not_found"}, status=status.HTTP_404_NOT_FOUND)
        if not api.cancel(task.pk):
            return Response(
                {"detail": "This task has already finished.", "code": "task_finished"},
                status=status.HTTP_409_CONFLICT,
            )
        task.refresh_from_db()
        return Response(TaskStatusSerializer(task).data, status=status.HTTP_202_ACCEPTED)
