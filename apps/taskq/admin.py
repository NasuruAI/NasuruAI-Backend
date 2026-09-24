from django.contrib import admin, messages

from . import api
from .models import EffectLedger, TaskRun


class EffectLedgerInline(admin.TabularInline):
    model = EffectLedger
    extra = 0
    can_delete = False
    readonly_fields = ("step", "result", "created_at")

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(TaskRun)
class TaskRunAdmin(admin.ModelAdmin):
    """The dead-letter queue lives here until the staff console has its screen
    (docs/nasuru-ai/ui/staff-console.md §8)."""

    list_display = (
        "created_at",
        "kind",
        "state",
        "queue",
        "attempts",
        "max_attempts",
        "not_before",
        "subject",
    )
    list_filter = ("state", "queue", "kind")
    search_fields = ("id", "kind", "subject", "singleflight_key", "coalesce_key", "error")
    date_hierarchy = "created_at"
    ordering = ("-created_at",)
    inlines = [EffectLedgerInline]
    actions = ["replay_selected", "cancel_selected"]
    readonly_fields = [f.name for f in TaskRun._meta.fields]

    def has_add_permission(self, request):
        return False

    @admin.action(description="Replay (dead or cancelled only)")
    def replay_selected(self, request, queryset):
        replayed = sum(1 for task_id in queryset.values_list("pk", flat=True) if api.replay(task_id))
        self.message_user(request, f"Replayed {replayed} of {queryset.count()} tasks.", messages.INFO)

    @admin.action(description="Cancel")
    def cancel_selected(self, request, queryset):
        cancelled = sum(1 for task_id in queryset.values_list("pk", flat=True) if api.cancel(task_id))
        self.message_user(request, f"Cancelled {cancelled} of {queryset.count()} tasks.", messages.INFO)
