"""Signals other modules listen to."""

from django.dispatch import Signal

#: Sent after commit whenever a confirmed fact, the questionnaire or the
#: occupation changes. Kwargs: ``candidate_id``, ``profile_version``. The rules
#: engine (B4) listens and enqueues a coalesced eligibility recompute.
profile_changed = Signal()
