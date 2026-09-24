from celery import shared_task

from . import services


@shared_task(name="ingestion.schedule_polls", ignore_result=True)
def schedule_polls() -> int:
    """Beat entry point: enqueue a durable poll for every feed that is due."""
    return services.schedule_due_polls()
