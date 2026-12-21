from django.contrib import admin

from .models import Intake, Requirement, Scholarship

# Programmes and institutions are the agency's (``apps.schools``); their entry
# requirements and intakes are edited inline on its programme admin.


class RequirementInline(admin.TabularInline):
    model = Requirement
    extra = 0


class IntakeInline(admin.TabularInline):
    model = Intake
    extra = 0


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
    raw_id_fields = ("institution",)
