from celery import shared_task

from . import services


@shared_task(name="sources.schedule_checks", ignore_result=True)
def schedule_checks() -> int:
    """Beat entry point: enqueue a durable check for every source that is due."""
    return services.schedule_due_checks()


@shared_task(name="sources.schedule_discovery", ignore_result=True)
def schedule_discovery() -> int:
    """Beat entry point: enqueue a daily reference-page discovery run per route."""
    return services.schedule_discovery()
