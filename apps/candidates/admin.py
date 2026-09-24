from django.contrib import admin

from .models import (
    Candidate,
    CandidateDocument,
    CandidateOccupation,
    DestinationChoice,
    OccupationCode,
    OccupationCrosswalk,
    ProfileFact,
    Questionnaire,
)


class ProfileFactInline(admin.TabularInline):
    model = ProfileFact
    extra = 0
    fields = ("kind", "status", "origin", "data", "version", "confirmed_at")
    readonly_fields = fields
    can_delete = False


class DestinationInline(admin.TabularInline):
    model = DestinationChoice
    extra = 0
    readonly_fields = ("country", "active", "chosen_at", "archived_at")
    can_delete = False


@admin.register(Candidate)
class CandidateAdmin(admin.ModelAdmin):
    """Support view. Documents are listed by name only; opening one is a
    logged action in the staff console (docs/nasuru-ai/ui/staff-console.md §9)."""

    list_display = ("user", "origin_country", "profile_version", "created_at")
    search_fields = ("user__email",)
    readonly_fields = ("user", "profile_version")
    inlines = [DestinationInline, ProfileFactInline]


@admin.register(CandidateDocument)
class CandidateDocumentAdmin(admin.ModelAdmin):
    list_display = ("original_filename", "candidate", "kind", "status", "facts_extracted", "created_at")
    list_filter = ("kind", "status")
    search_fields = ("candidate__user__email", "original_filename")
    exclude = ("file",)
    readonly_fields = ("sha256", "size_bytes", "content_type", "extraction_task_id")


@admin.register(Questionnaire)
class QuestionnaireAdmin(admin.ModelAdmin):
    list_display = ("candidate", "nationality", "completed_at")
    search_fields = ("candidate__user__email",)


@admin.register(OccupationCode)
class OccupationCodeAdmin(admin.ModelAdmin):
    list_display = ("system", "code", "title", "teer")
    list_filter = ("system",)
    search_fields = ("code", "title")


@admin.register(OccupationCrosswalk)
class OccupationCrosswalkAdmin(admin.ModelAdmin):
    list_display = ("from_system", "from_code", "to_system", "to_code")
    list_filter = ("from_system", "to_system")
    search_fields = ("from_code", "to_code")


@admin.register(CandidateOccupation)
class CandidateOccupationAdmin(admin.ModelAdmin):
    list_display = ("candidate", "system", "code", "title", "is_primary")
