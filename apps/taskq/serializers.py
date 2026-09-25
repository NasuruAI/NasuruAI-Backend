"""Serializers for the task status API (apps.taskq.views)."""

from rest_framework import serializers

from .models import TaskRun

State = TaskRun.State

# What a client sees. Internal states (dispatched, lease details, raw errors)
# are ours; a client needs to know only whether to keep waiting.
PUBLIC_STATE = {
    State.PENDING: "queued",
    State.DISPATCHED: "queued",
    State.RUNNING: "running",
    State.FAILED: "retrying",
    State.SUCCEEDED: "succeeded",
    State.DEAD: "failed",
    State.CANCELLED: "cancelled",
}


class TaskStatusSerializer(serializers.ModelSerializer):
    state = serializers.SerializerMethodField()
    result = serializers.SerializerMethodField()

    class Meta:
        model = TaskRun
        fields = ("id", "kind", "state", "progress", "result", "created_at", "updated_at", "finished_at")

    def get_state(self, obj) -> str:
        return PUBLIC_STATE[obj.state]

    def get_result(self, obj) -> dict | list | None:
        return obj.result if obj.state == State.SUCCEEDED else None
