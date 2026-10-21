from django.contrib import admin

from .models import Plan, Subscription, SubscriptionOrder, UsageCounter, UsageLedger


@admin.register(Plan)
class PlanAdmin(admin.ModelAdmin):
    list_display = (
        "code",
        "name",
        "currency",
        "period",
        "weekly_price",
        "monthly_price",
        "yearly_price",
        "is_active",
    )
    list_editable = ("is_active",)
    readonly_fields = ("monthly_full_price", "monthly_price", "yearly_full_price", "yearly_price")
    fieldsets = (
        (None, {"fields": ("code", "name", "tagline", "period", "currency", "is_active", "display_order")}),
        (
            "Pricing (set the weekly price and the discounts; month and year are derived)",
            {
                "fields": (
                    "weekly_price",
                    "weeks_per_month",
                    "monthly_discount_percent",
                    "monthly_full_price",
                    "monthly_price",
                    "yearly_discount_percent",
                    "yearly_full_price",
                    "yearly_price",
                )
            },
        ),
        ("Allowances", {"fields": ("limits", "features")}),
        ("Legacy", {"classes": ("collapse",), "fields": ("price_amount", "duration_days", "auto_renew")}),
    )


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
