"""Signals other modules listen to."""

from django.dispatch import Signal

#: Sent after commit when an answer pack is ready. Kwargs: ``pack_id``,
#: ``candidate_id``, ``job_id``. The board (B14) moves a saved card along.
pack_ready = Signal()
