from django.contrib import admin

from .models import Plan, Subscription, SubscriptionOrder, UsageCounter, UsageLedger


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "price_amount",
        "currency",
        "period",
        "duration_days",
        "auto_renew",
        "is_active",
    )
    list_editable = ("is_active",)


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = ("candidate", "plan", "status", "starts_at", "ends_at", "auto_renew")
    list_filter = ("status", "plan")
    search_fields = ("candidate__user__email",)


@admin.register(SubscriptionOrder)
class SubscriptionOrderAdmin(admin.ModelAdmin):
    list_display = ("candidate", "plan", "payment", "status", "fulfilled_at")
    list_filter = ("status",)
    readonly_fields = ("candidate", "plan", "payment", "status", "fulfilled_at")


@admin.register(UsageCounter)
class UsageCounterAdmin(admin.ModelAdmin):
    list_display = ("candidate", "meter", "period", "used")
    list_filter = ("meter", "period")


@admin.register(UsageLedger)
class UsageLedgerAdmin(admin.ModelAdmin):
    list_display = ("candidate", "meter", "period", "key", "refunded", "created_at")
    list_filter = ("meter", "refunded")
