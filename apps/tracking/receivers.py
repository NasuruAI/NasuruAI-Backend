"""The board reacting to the rest of the product."""

from django.dispatch import receiver

from apps.answerpacks.signals import pack_ready
from apps.catalogue.signals import deadline_changed

from . import services


@receiver(deadline_changed, dispatch_uid="tracking.reschedule_on_deadline_change")
def reschedule_on_deadline_change(sender, intake_id, old, new, **kwargs):
    services.reschedule_intake(intake_id)


@receiver(pack_ready, dispatch_uid="tracking.move_on_pack_ready")
def move_on_pack_ready(sender, pack_id, candidate_id, job_id, **kwargs):
    services.mark_pack_ready(candidate_id, job_id)
