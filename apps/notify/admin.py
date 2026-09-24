from django.contrib import admin

from .models import Delivery, Device, Preference


@admin.register(Delivery)
class DeliveryAdmin(admin.ModelAdmin):
    list_display = (
        "dedupe_key",
        "channel",
        "recipient",
        "state",
        "not_before",
        "sent_at",
        "attempts",
        "uncertain_resend",
    )
    list_filter = ("state", "channel", "category", "uncertain_resend")
    search_fields = ("dedupe_key",)
    raw_id_fields = ("recipient",)


@admin.register(Device)
class DeviceAdmin(admin.ModelAdmin):
    list_display = ("user", "platform", "app_version", "enabled", "last_seen_at")
    list_filter = ("platform", "enabled")
    raw_id_fields = ("user",)


@admin.register(Preference)
class PreferenceAdmin(admin.ModelAdmin):
    list_display = ("user", "category", "channel", "enabled")
    raw_id_fields = ("user",)
