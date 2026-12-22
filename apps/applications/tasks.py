from celery import shared_task


@shared_task(name="applications.deadline_reminders", ignore_result=True)
def deadline_reminders() -> dict:
    """Beat, daily: remind students before their Study applications' deadlines."""
    from . import reminders

    return reminders.schedule_all()
