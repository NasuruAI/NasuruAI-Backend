from django.apps import AppConfig


class JobsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.jobs"
    verbose_name = "Jobs and verification"

    def ready(self):
        from . import receivers  # noqa: F401 - turn ingested postings into verified jobs
