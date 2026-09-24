from django.contrib import admin

from .models import AtsRegressionRun


@admin.register(AtsRegressionRun)
class AtsRegressionRunAdmin(admin.ModelAdmin):
    list_display = ("ats", "run_on", "checked", "passed", "rate", "alerted")
    list_filter = ("ats", "alerted")
    readonly_fields = ("failing",)
