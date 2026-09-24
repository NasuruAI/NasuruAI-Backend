from celery import shared_task


@shared_task(name="tracking.inbox_sync", ignore_result=True)
def inbox_sync() -> dict:
    """Beat, hourly: connected inboxes become board suggestions (US-504)."""
    from . import inbox

    return inbox.sync_all()
