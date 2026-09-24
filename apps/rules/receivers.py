"""Keep eligibility in step with the profile."""

from django.db import transaction
from django.dispatch import receiver

from apps.candidates.signals import profile_changed

from . import services


@receiver(profile_changed, dispatch_uid="rules.recompute_on_profile_change")
def recompute_on_profile_change(sender, candidate_id, profile_version, **kwargs):
    # profile_changed fires after commit; open a transaction so the task row
    # commits (and publishes) as one unit.
    with transaction.atomic():
        services.enqueue_recompute(candidate_id)
