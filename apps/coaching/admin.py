from django.contrib import admin

from .models import Attempt, QuestionSet, Session


@admin.register(QuestionSet)
class QuestionSetAdmin(admin.ModelAdmin):
    list_display = ("title", "kind", "country", "is_active")
    list_filter = ("kind", "country", "is_active")


class AttemptInline(admin.TabularInline):
    model = Attempt
    extra = 0
    readonly_fields = ("index", "number", "status", "scores", "duration_seconds")
    fields = readonly_fields
    can_delete = False


@admin.register(Session)
class SessionAdmin(admin.ModelAdmin):
    list_display = ("pk", "candidate", "kind", "status", "created_at")
    list_filter = ("kind", "status")
    raw_id_fields = ("candidate", "job", "route", "question_set")
    inlines = [AttemptInline]
