from django.apps import AppConfig


class RulesConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.rules"
    verbose_name = "Rules and eligibility"

    def ready(self):
        # Recompute eligibility whenever a profile changes (coalesced).
        from . import receivers  # noqa: F401
