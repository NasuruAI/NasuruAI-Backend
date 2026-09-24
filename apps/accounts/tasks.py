from celery import shared_task


@shared_task(name="accounts.purge_phone_codes", ignore_result=True)
def purge_phone_codes() -> int:
    """Beat, daily: drop sign-in code rows older than a day. They only matter
    for ten minutes (the code) and an hour (the sending limit)."""
    from . import phone_auth

    return phone_auth.purge_old_codes()
