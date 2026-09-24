"""Signals other apps listen to."""

from django.dispatch import Signal

#: Sent inside the transaction that marks a payment successful (exactly once
#: per payment, because ``mark_payment_successful`` is idempotent). Kwargs:
#: ``payment``. Receivers must be idempotent too and must not swallow errors:
#: an exception rolls the success back, and the webhook is retried.
payment_succeeded = Signal()
