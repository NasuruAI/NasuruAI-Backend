from django.contrib import admin

from .models import Fact, FreshnessLog, FxRate, ReviewItem, Source


@admin.register(Source)
class SourceAdmin(admin.ModelAdmin):
    list_display = ("name", "country", "kind", "status", "last_fetched_at", "last_verified_at", "is_active")
    list_filter = ("status", "kind", "country", "is_active", "watch")
    search_fields = ("name", "url", "publisher")
    readonly_fields = (
        "status",
        "content_hash",
        "etag",
        "last_modified_header",
        "last_fetched_at",
        "last_changed_at",
        "last_verified_at",
        "consecutive_failures",
        "last_error",
    )


@admin.register(ReviewItem)
class ReviewItemAdmin(admin.ModelAdmin):
    list_display = ("source", "kind", "status", "detected_at", "due_at", "resolved_by")
    list_filter = ("status", "kind", "source__country")
    search_fields = ("source__name", "detail", "resolution_note")
    readonly_fields = ("baseline_text", "old_hash", "new_hash", "diff", "detected_at")


@admin.register(FreshnessLog)
class FreshnessLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "source", "action", "actor", "facts_reverified")
    list_filter = ("action",)

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Fact)
class FactAdmin(admin.ModelAdmin):
    list_display = ("key", "value", "unit", "country", "source", "verified_at", "recheck_after")
    search_fields = ("key", "label")
    list_filter = ("country",)


@admin.register(FxRate)
class FxRateAdmin(admin.ModelAdmin):
    list_display = ("base", "quote", "kind", "rate", "as_of", "source")
    list_filter = ("kind", "base", "quote")
