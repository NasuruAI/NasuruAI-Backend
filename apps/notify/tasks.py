from celery import shared_task

from . import services


@shared_task(name="notify.dispatch_due", ignore_result=True)
def dispatch_due() -> int:
    """Beat, every minute: hand due ledger rows to the durable queue."""
    return services.dispatch_due()


@shared_task(name="notify.sweep", ignore_result=True)
def sweep() -> dict:
    """Beat, every five minutes: recover rows stuck in ``sending``."""
    return services.sweep()
