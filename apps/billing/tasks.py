from celery import shared_task

from . import services


@shared_task(name="billing.expire_ended", ignore_result=True)
def expire_ended() -> int:
    return services.expire_ended()
