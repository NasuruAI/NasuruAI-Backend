from django.contrib import admin

from .models import (
    DomainRecord,
    Employer,
    Job,
    JobCheck,
    OfferCheck,
    SavedJob,
    ScamReport,
    SponsorRegisterEntry,
)


@admin.register(Employer)
class EmployerAdmin(admin.ModelAdmin):
    list_display = ("name", "country", "domain", "registry_status", "is_blocked")
    list_filter = ("country", "registry_status", "is_blocked")
    search_fields = ("name", "normalized_name", "domain")


@admin.register(SponsorRegisterEntry)
class SponsorRegisterEntryAdmin(admin.ModelAdmin):
    list_display = ("organisation_name", "register", "town", "rating", "verified_at")
    list_filter = ("register",)
    search_fields = ("organisation_name", "normalized_name")


class JobCheckInline(admin.TabularInline):
    model = JobCheck
    extra = 0
    readonly_fields = ("kind", "outcome", "points", "max_points", "evidence", "source_url", "checked_at")
    can_delete = False


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "employer",
        "country",
        "trust_score",
        "trust_band",
        "visible",
        "hidden_by_moderator",
        "closed_at",
    )
    list_filter = ("country", "trust_band", "visible", "hidden_by_moderator")
    search_fields = ("title", "employer__name")
    raw_id_fields = ("employer",)
    exclude = ("embedding",)
    inlines = [JobCheckInline]


@admin.register(SavedJob)
class SavedJobAdmin(admin.ModelAdmin):
    list_display = ("candidate", "job", "created_at")
    raw_id_fields = ("candidate", "job")


@admin.register(OfferCheck)
class OfferCheckAdmin(admin.ModelAdmin):
    list_display = ("pk", "candidate", "status", "verdict", "created_at")
    list_filter = ("status", "verdict")
    raw_id_fields = ("candidate", "employer")
    readonly_fields = ("extracted", "results", "task_id")


@admin.register(ScamReport)
class ScamReportAdmin(admin.ModelAdmin):
    list_display = ("pk", "company_name", "sender_domain", "status", "published", "created_at")
    list_filter = ("status", "published")
    search_fields = ("company_name", "sender_domain")
    raw_id_fields = ("reporter", "job", "employer", "offer_check", "reviewed_by")


@admin.register(DomainRecord)
class DomainRecordAdmin(admin.ModelAdmin):
    list_display = ("domain", "status", "registered_at", "checked_at")
    search_fields = ("domain",)
