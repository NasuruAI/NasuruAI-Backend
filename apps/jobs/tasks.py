from celery import shared_task


@shared_task(name="jobs.job_alert_digests", ignore_result=True)
def job_alert_digests() -> dict:
    """Beat, daily: new matching jobs, one digest per candidate (US-204)."""
    from . import alerts

    return alerts.run_digests()
