"""Serializers for the application board."""

from typing import cast

from rest_framework import serializers

from .models import TRANSITIONS, Application, Event, InboxConnection, State, Suggestion


class EventSerializer(serializers.ModelSerializer):
    class Meta:
        model = Event
        fields: tuple[str, ...] = ("from_state", "to_state", "version", "actor", "note", "created_at")


class SuggestionSerializer(serializers.ModelSerializer):
    class Meta:
        model = Suggestion
        fields: tuple[str, ...] = (
            "id",
            "proposed_state",
            "based_on_version",
            "source",
            "summary",
            "status",
            "created_at",
        )


class CardSerializer(serializers.ModelSerializer):
    state_label = serializers.CharField(source="get_state_display", read_only=True)
    next_states = serializers.SerializerMethodField()
    deadline = serializers.DateField(source="intake.deadline", default=None, read_only=True)
    pending_suggestion = serializers.SerializerMethodField()

    class Meta:
        model = Application
        fields: tuple[str, ...] = (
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
            "source_url",
            "pending_suggestion",
            "updated_at",
        )

    def get_next_states(self, obj) -> list[dict]:
        return [{"state": s, "label": State(s).label} for s in State.values if s in TRANSITIONS[obj.state]]

    def get_pending_suggestion(self, obj) -> dict | None:
        """The board shows at most one dashed "suggested move" ghost per card
        (web.md §11.1); `pending_suggestions` is prefetched by BoardView."""
        pending = getattr(obj, "pending_suggestions", None)
        if pending is None:
            pending = list(obj.suggestions.filter(status=Suggestion.Status.PENDING)[:1])
        if not pending:
            return None
        suggestion = pending[0]
        return {
            "id": str(suggestion.id),
            "proposed_state": suggestion.proposed_state,
            "proposed_state_label": State(suggestion.proposed_state).label,
            "summary": suggestion.summary,
        }


class CardDetailSerializer(CardSerializer):
    events = EventSerializer(many=True, read_only=True)
    suggestions = serializers.SerializerMethodField()

    class Meta(CardSerializer.Meta):
        fields: tuple[str, ...] = (*CardSerializer.Meta.fields, "events", "suggestions")

    def get_suggestions(self, obj) -> list[dict]:
        return cast(
            "list[dict]",
            SuggestionSerializer(obj.suggestions.exclude(status=Suggestion.Status.DISMISSED), many=True).data,
        )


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


# ---------------------------------------------------------------------------
# Inbox connection (US-504)
# ---------------------------------------------------------------------------


class InboxConnectionSerializer(serializers.ModelSerializer):
    class Meta:
        model = InboxConnection
        fields: tuple[str, ...] = (
            "provider",
            "email_address",
            "scopes",
            "status",
            "last_synced_at",
            "last_error",
            "created_at",
        )
        read_only_fields = fields


class InboxAuthorizationSerializer(serializers.Serializer):
    authorization_url = serializers.URLField()


class InboxCallbackSerializer(serializers.Serializer):
    code = serializers.CharField(max_length=2000)
    state = serializers.CharField(max_length=2000)


class InboxSyncResultSerializer(serializers.Serializer):
    suggestions = serializers.IntegerField()


class DeadlineSerializer(serializers.Serializer):
    """One of the candidate's own tracked deadlines (web.md §10.4), from a
    board card's intake. Types beyond "application" (scholarship, deposit,
    visa) aren't modelled yet — see the web build checklist."""

    id = serializers.UUIDField(help_text="The board card this deadline belongs to.")
    type = serializers.CharField(default="application")
    kind = serializers.ChoiceField(choices=Application.Kind.choices)
    title = serializers.CharField()
    organisation = serializers.CharField()
    country = serializers.CharField()
    state = serializers.ChoiceField(choices=State.choices)
    date = serializers.DateField()
    note = serializers.CharField(allow_blank=True)


class MyDeadlinesSerializer(serializers.Serializer):
    results = DeadlineSerializer(many=True)
