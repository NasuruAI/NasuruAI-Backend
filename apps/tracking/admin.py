from django.contrib import admin

from .models import Application, Event, Suggestion


class EventInline(admin.TabularInline):
    model = Event
    extra = 0
    readonly_fields = ("from_state", "to_state", "version", "actor", "note", "created_at")
    can_delete = False


@admin.register(Application)
class ApplicationAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "organisation",
        "candidate",
        "kind",
        "state",
        "version",
        "archived",
        "updated_at",
    )
    list_filter = ("kind", "state", "archived")
    search_fields = ("title", "organisation")
    raw_id_fields = ("candidate", "job", "programme", "intake")
    inlines = [EventInline]


@admin.register(Suggestion)
class SuggestionAdmin(admin.ModelAdmin):
    list_display = ("application", "proposed_state", "based_on_version", "source", "status", "created_at")
    list_filter = ("status", "source")
    raw_id_fields = ("application",)
