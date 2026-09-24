from django.contrib import admin

from .models import Answer, AnswerPack, FormField, FormSchema, GeneratedDocument


@admin.register(GeneratedDocument)
class GeneratedDocumentAdmin(admin.ModelAdmin):
    list_display = (
        "pk",
        "candidate",
        "kind",
        "country",
        "status",
        "pages",
        "over_length",
        "flagged",
        "created_at",
    )
    list_filter = ("kind", "country", "status")
    raw_id_fields = ("candidate", "job")
    readonly_fields = ("content", "task_id")


class FormFieldInline(admin.TabularInline):
    model = FormField
    extra = 0
    fields = ("order", "key", "label", "field_type", "category", "required", "max_length")
    readonly_fields = fields
    can_delete = False


@admin.register(FormSchema)
class FormSchemaAdmin(admin.ModelAdmin):
    list_display = ("job", "ats", "extractor", "status", "created_at")
    list_filter = ("ats", "status")
    raw_id_fields = ("job",)
    inlines = [FormFieldInline]


class AnswerInline(admin.TabularInline):
    model = Answer
    extra = 0
    fields = ("field", "kind", "value", "source", "flagged", "edited")
    readonly_fields = fields
    can_delete = False


@admin.register(AnswerPack)
class AnswerPackAdmin(admin.ModelAdmin):
    list_display = ("pk", "candidate", "job", "status", "profile_version", "created_at")
    list_filter = ("status",)
    raw_id_fields = ("candidate", "job", "form_schema")
    inlines = [AnswerInline]
