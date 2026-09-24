from django.apps import AppConfig


class TrackingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.tracking"
    verbose_name = "Application tracking"

    def ready(self):
        from . import receivers  # noqa: F401 - deadlines moving, answer packs finishing
