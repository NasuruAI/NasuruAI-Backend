from django.contrib import admin

from .models import Institution, Intake, Programme, Requirement, Scholarship


@admin.register(Institution)
class InstitutionAdmin(admin.ModelAdmin):
    list_display = ("name", "country", "city", "kind", "licensed_student_sponsor", "dli_number")
    list_filter = ("country", "kind")
    search_fields = ("name",)


class RequirementInline(admin.TabularInline):
    model = Requirement
    extra = 0


class IntakeInline(admin.TabularInline):
    model = Intake
    extra = 0


@admin.register(Programme)
class ProgrammeAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "institution",
        "level",
        "language",
        "tuition_amount",
        "tuition_currency",
        "is_active",
    )
    list_filter = ("level", "language", "institution__country")
    search_fields = ("name", "subject", "institution__name")
    raw_id_fields = ("institution",)
    inlines = [RequirementInline, IntakeInline]


@admin.register(Scholarship)
class ScholarshipAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "provider",
        "automatic",
        "deadline",
        "return_home_required",
        "is_active",
        "featured",
    )
    list_editable = ("is_active", "featured")
    list_filter = ("automatic", "is_active", "featured")
    search_fields = ("name", "provider")
