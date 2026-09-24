from django.apps import AppConfig


class TaskqConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.taskq"
    verbose_name = "Durable task queue"

    def ready(self):
        # Every app declares its task kinds in a ``handlers`` module. Importing
        # them here means the registry is complete in every process — the web
        # process needs it to enqueue (queue and priority come from the spec),
        # and the worker needs it to run.
        from django.utils.module_loading import autodiscover_modules

        autodiscover_modules("handlers")
