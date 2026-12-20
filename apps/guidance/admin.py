from django.contrib import admin

from .models import (
    ArrivalItem,
    ChecklistItem,
    CredentialGuide,
    CredentialRequest,
    GuideAnswer,
    HelpConversation,
    HelpMessage,
    HelpTopic,
    PortalFee,
)


@admin.register(GuideAnswer)
class GuideAnswerAdmin(admin.ModelAdmin):
    list_display = ("question", "route", "status", "partial", "asked_count", "created_at")
    list_filter = ("status", "route")
    readonly_fields = ("citations",)


@admin.register(ChecklistItem)
class ChecklistItemAdmin(admin.ModelAdmin):
    list_display = ("title", "route", "document_kind", "rule_key", "order")
    list_filter = ("route",)


@admin.register(PortalFee)
class PortalFeeAdmin(admin.ModelAdmin):
    list_display = ("portal", "label", "country", "amount", "currency")
    list_filter = ("country",)


@admin.register(CredentialGuide)
class CredentialGuideAdmin(admin.ModelAdmin):
    list_display = ("institution", "typical_days")
    search_fields = ("institution",)


@admin.register(CredentialRequest)
class CredentialRequestAdmin(admin.ModelAdmin):
    list_display = ("institution", "recipient", "candidate", "status")
    raw_id_fields = ("candidate", "guide")


@admin.register(ArrivalItem)
class ArrivalItemAdmin(admin.ModelAdmin):
    list_display = ("title", "country", "city", "category", "due_within_days", "is_scam_warning")
    list_filter = ("country", "category")


@admin.register(HelpTopic)
class HelpTopicAdmin(admin.ModelAdmin):
    """Nasuru's own help pages. The assistant quotes them word for word."""

    list_display = ("title", "slug", "link", "is_active", "display_order")
    list_editable = ("is_active", "display_order")
    prepopulated_fields = {"slug": ("title",)}


class HelpMessageInline(admin.TabularInline):
    model = HelpMessage
    extra = 0
    can_delete = False
    fields = ("role", "kind", "text", "route", "partial", "created_at")
    readonly_fields = fields


@admin.register(HelpConversation)
class HelpConversationAdmin(admin.ModelAdmin):
    """What people ask and what they were told: read-only, for improving help topics."""

    list_display = ("id", "user", "created_at")
    readonly_fields = ("user",)
    inlines = (HelpMessageInline,)

    def has_add_permission(self, request):
        return False
