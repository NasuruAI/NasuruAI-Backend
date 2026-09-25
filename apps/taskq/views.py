"""Task progress for the client that started the work (docs/nasuru-ai/mobile-app.md §4).

Long operations answer ``202 Accepted`` with a task id; the client polls here.
Polling carries an ETag, so an unchanged task costs a ~200-byte ``304`` — the
cheap option on a metered Nigerian connection.
"""

from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from . import api
from .models import TaskRun
from .serializers import TaskStatusSerializer


def _own_task(request, task_id):
    return TaskRun.objects.filter(pk=task_id, owner=request.user).first()


def _etag(task: TaskRun) -> str:
    return f'"{int(task.updated_at.timestamp() * 1_000_000)}-{task.state}"'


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
