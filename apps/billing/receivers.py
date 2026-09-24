"""Fulfil subscriptions when the payments engine confirms a payment."""

from django.dispatch import receiver

from apps.payments.signals import payment_succeeded

from . import services


@receiver(payment_succeeded, dispatch_uid="billing.fulfil_on_payment")
def fulfil_on_payment(sender, payment, **kwargs):
    if payment.purpose == payment.Purpose.SUBSCRIPTION:
        services.fulfil(payment)
