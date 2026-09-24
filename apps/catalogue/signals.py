"""Signals other modules listen to."""

from django.dispatch import Signal

#: Sent after commit when an intake's deadline is set, moved or removed.
#: Kwargs: ``intake_id``, ``old`` and ``new`` (dates or None). Reminders (B14)
#: reschedule what hasn't been sent and never repeat what has.
deadline_changed = Signal()
