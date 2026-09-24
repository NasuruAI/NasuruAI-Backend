"""Serializers for the application board."""

from rest_framework import serializers

from .models import TRANSITIONS, Application, Event, State, Suggestion


class EventSerializer(serializers.ModelSerializer):
    class Meta:
        model = Event
        fields = ("from_state", "to_state", "version", "actor", "note", "created_at")


class SuggestionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Suggestion
        fields = ("id", "proposed_state", "based_on_version", "source", "summary", "status", "created_at")


class CardSerializer(serializers.ModelSerializer):
    state_label = serializers.CharField(source="get_state_display", read_only=True)
    next_states = serializers.SerializerMethodField()
    deadline = serializers.DateField(source="intake.deadline", default=None, read_only=True)

    class Meta:
        model = Application
        fields = (
            "id",
            "kind",
            "job",
            "programme",
            "intake",
            "title",
            "organisation",
            "country",
            "state",
            "state_label",
            "next_states",
            "version",
            "applied_at",
            "visa_outcome",
            "deadline",
            "notes",
            "updated_at",
        )

    def get_next_states(self, obj) -> list[dict]:
        return [{"state": s, "label": State(s).label} for s in State.values if s in TRANSITIONS[obj.state]]


class CardDetailSerializer(CardSerializer):
    events = EventSerializer(many=True, read_only=True)
    suggestions = serializers.SerializerMethodField()

    class Meta(CardSerializer.Meta):
        fields = (*CardSerializer.Meta.fields, "events", "suggestions")

    def get_suggestions(self, obj) -> list[dict]:
        return SuggestionSerializer(
            obj.suggestions.exclude(status=Suggestion.Status.DISMISSED), many=True
        ).data


class CreateCardSerializer(serializers.Serializer):
    job = serializers.UUIDField(required=False, allow_null=True, default=None)
    programme = serializers.UUIDField(required=False, allow_null=True, default=None)
    intake = serializers.UUIDField(required=False, allow_null=True, default=None)

    def validate(self, attrs):
        if bool(attrs["job"]) == bool(attrs["programme"]):
            raise serializers.ValidationError("Give a job or a programme.")
        return attrs


class MoveSerializer(serializers.Serializer):
    to = serializers.ChoiceField(choices=State.choices)
    version = serializers.IntegerField(min_value=1)
    note = serializers.CharField(required=False, allow_blank=True, max_length=500, default="")
    visa_outcome = serializers.ChoiceField(
        choices=Application.VisaOutcome.choices, required=False, allow_blank=True, default=""
    )


class NotesSerializer(serializers.Serializer):
    notes = serializers.CharField(allow_blank=True, max_length=10000)
    version = serializers.IntegerField(min_value=1)
