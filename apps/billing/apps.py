from django.apps import AppConfig


class BillingConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.billing"
    verbose_name = "Nasuru AI subscriptions"

    def ready(self):
        from . import receivers  # noqa: F401 - fulfil subscriptions on payment success
