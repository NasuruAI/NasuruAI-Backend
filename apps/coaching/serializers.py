"""Serializers for interview practice (prefixed to keep OpenAPI names unique)."""

from rest_framework import serializers

from .models import Attempt, Kind, QuestionSet, Session


class CoachingStartSerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=Kind.choices)
    job = serializers.UUIDField(required=False, allow_null=True, default=None)
    route = serializers.SlugField(required=False, allow_blank=True, default="")


class CoachingAttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = Attempt
        fields: tuple[str, ...] = (
            "id",
            "index",
            "number",
            "transcript",
            "duration_seconds",
            "status",
            "scores",
            "feedback",
            "task_id",
            "created_at",
        )


class CoachingSessionSerializer(serializers.ModelSerializer):
    kind_label = serializers.CharField(source="get_kind_display", read_only=True)
    attempts = CoachingAttemptSerializer(many=True, read_only=True)
    job_title = serializers.CharField(source="job.title", default=None, read_only=True)
    route = serializers.CharField(source="route.code", default=None, read_only=True)

    class Meta:
        model = Session
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "kind_label",
            "job",
            "job_title",
            "route",
            "questions",
            "status",
            "summary",
            "attempts",
            "task_id",
            "error",
            "error_code",
            "created_at",
        )


class CoachingAnswerSerializer(serializers.Serializer):
    index = serializers.IntegerField(min_value=0)
    transcript = serializers.CharField(max_length=10000)
    duration_seconds = serializers.IntegerField(min_value=1, max_value=900)


class CoachingQuestionSetSerializer(serializers.ModelSerializer):
    class Meta:
        model = QuestionSet
        fields: tuple[str, ...] = (
            "id",
            "kind",
            "country",
            "route",
            "title",
            "questions",
            "is_active",
            "source",
            "verified_at",
            "recheck_after",
        )
        read_only_fields = ("verified_at", "recheck_after")

    def validate_questions(self, value):
        if (
            not isinstance(value, list)
            or not value
            or not all(isinstance(q, dict) and q.get("text") for q in value)
        ):
            raise serializers.ValidationError('A list of {"text": …, "why_asked": …}.')
        return value
