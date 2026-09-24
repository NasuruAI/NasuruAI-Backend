"""Signals other modules listen to."""

from django.dispatch import Signal

#: Sent after a feed poll commits. Kwargs: ``feed_id``, ``created``, ``updated``,
#: ``closed`` (lists of RawPosting ids). Jobs and verification (B9) listen.
postings_changed = Signal()
