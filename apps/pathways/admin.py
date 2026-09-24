from django.contrib import admin

from .models import CandidatePlan, RouteCost, ShareLink, Todo


@admin.register(RouteCost)
class RouteCostAdmin(admin.ModelAdmin):
    list_display = ("route", "category", "label", "amount", "currency", "per", "verified_at")
    list_filter = ("category", "route__country")
    search_fields = ("label", "route__code")


@admin.register(CandidatePlan)
class CandidatePlanAdmin(admin.ModelAdmin):
    list_display = ("candidate", "country", "steps", "chosen_at")


@admin.register(Todo)
class TodoAdmin(admin.ModelAdmin):
    list_display = ("candidate", "title", "status", "sort_order")
    list_filter = ("status",)


@admin.register(ShareLink)
class ShareLinkAdmin(admin.ModelAdmin):
    list_display = ("candidate", "created_at", "revoked_at", "view_count")
    exclude = ("token",)
