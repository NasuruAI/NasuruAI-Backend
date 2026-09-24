from celery import shared_task
from django.db import transaction
from django.utils import timezone

from apps.taskq.api import enqueue


@shared_task(name="ops.nightly_ats_regression", ignore_result=True)
def nightly_ats_regression() -> str:
    """Beat, nightly: one durable regression run per day (single-flight on the date)."""
    today = timezone.localdate()
    with transaction.atomic():
        enqueued = enqueue(
            "ops.ats_regression",
            {"run_on": today.isoformat()},
            singleflight_key=f"ops.ats_regression:{today}",
        )
    return str(enqueued.id)
