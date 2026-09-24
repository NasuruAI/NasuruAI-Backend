from celery import shared_task

from . import services, uploads


@shared_task(name="candidates.expiry_reminders", ignore_result=True)
def expiry_reminders() -> int:
    """Beat, daily: remind candidates of documents about to expire (once each)."""
    return services.schedule_expiry_reminders()


@shared_task(name="candidates.expire_uploads", ignore_result=True)
def expire_uploads() -> int:
    """Beat, hourly: drop resumable uploads nobody finished."""
    return uploads.expire_stale()


@shared_task(name="candidates.expire_exports", ignore_result=True)
def expire_exports() -> int:
    """Beat, daily: data exports are kept for 7 days."""
    from . import data_rights

    return data_rights.expire_exports()
