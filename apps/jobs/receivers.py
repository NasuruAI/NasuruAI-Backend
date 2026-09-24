"""Turn every committed feed poll into job work."""

from django.db import transaction
from django.dispatch import receiver

from apps.ingestion.signals import postings_changed
from apps.taskq.api import enqueue


@receiver(postings_changed, dispatch_uid="jobs.process_on_postings_changed")
def process_on_postings_changed(sender, feed_id, created, updated, closed, **kwargs):
    posting_ids = [str(pk) for pk in [*created, *updated, *closed]]
    if not posting_ids:
        return
    # postings_changed fires after commit; open a transaction so the task row
    # commits (and publishes) as one unit.
    with transaction.atomic():
        enqueue("jobs.process_postings", {"posting_ids": posting_ids}, subject=f"feed {feed_id}")
