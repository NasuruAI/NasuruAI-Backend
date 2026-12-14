from django.contrib import admin

from .models import EligibilityChange, EligibilityResult, NationalityGate, Route, RulesetVersion, RuleVersion


class RuleVersionInline(admin.TabularInline):
    model = RuleVersion
    fk_name = "route"
    extra = 0
    fields = ("key", "group", "status", "value", "unit", "effective_from", "effective_to", "approved_by")
    readonly_fields = fields
    can_delete = False
    show_change_link = True


@admin.register(Route)
class RouteAdmin(admin.ModelAdmin):
    list_display = ("code", "country", "name", "family", "leads_to_pr", "is_active")
    list_filter = ("country", "family", "is_active")
    search_fields = ("code", "name")
    filter_horizontal = ("leads_to", "reference_sources")
    inlines = [RuleVersionInline]


@admin.register(RuleVersion)
class RuleVersionAdmin(admin.ModelAdmin):
    """Read-mostly: the staff API owns the draft → approve workflow, so four
    eyes can't be bypassed from here."""

    list_display = (
        "route",
        "key",
        "status",
        "value",
        "unit",
        "effective_from",
        "effective_to",
        "approved_by",
    )
    list_filter = ("status", "route__country")
    search_fields = ("route__code", "key", "description")

    def has_change_permission(self, request, obj=None):
        return False

    def has_add_permission(self, request):
        return False


@admin.register(NationalityGate)
class NationalityGateAdmin(admin.ModelAdmin):
    list_display = ("route", "nationality", "effect", "effective_from", "effective_to")
    list_filter = ("effect", "nationality")


@admin.register(EligibilityResult)
class EligibilityResultAdmin(admin.ModelAdmin):
    list_display = ("candidate", "route", "status", "profile_version", "ruleset_version", "computed_at")
    list_filter = ("status", "route__country")
    readonly_fields = [f.name for f in EligibilityResult._meta.fields]


@admin.register(EligibilityChange)
class EligibilityChangeAdmin(admin.ModelAdmin):
    list_display = ("candidate", "route", "from_status", "to_status", "cause", "created_at")


admin.site.register(RulesetVersion)
