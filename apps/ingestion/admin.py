from django.contrib import admin

from .models import Feed, IngestionRun, RawPosting


@admin.register(Feed)
class FeedAdmin(admin.ModelAdmin):
    list_display = (
        "provider",
        "identifier",
        "employer_name",
        "status",
        "open_postings",
        "last_polled_at",
        "is_active",
    )
    list_filter = ("provider", "status", "is_active")
    search_fields = ("identifier", "employer_name")


@admin.register(RawPosting)
class RawPostingAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "company",
        "location_text",
        "countries",
        "salary_min",
        "salary_currency",
        "closed_at",
    )
    list_filter = ("feed__provider", "salary_is_estimate")
    search_fields = ("title", "company", "external_id")


@admin.register(IngestionRun)
class IngestionRunAdmin(admin.ModelAdmin):
    list_display = (
        "feed",
        "status",
        "fetched",
        "created_count",
        "updated_count",
        "closed_count",
        "dropped",
        "created_at",
    )
    list_filter = ("status",)
