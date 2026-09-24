"""After rotating the master key: re-wrap every candidate's data key with it.

    VAULT_MASTER_KEY=<new> VAULT_MASTER_KEY_ID=v2 VAULT_PREVIOUS_MASTER_KEYS=v1:<old> \\
        python manage.py vault_rewrap

Files are untouched. Idempotent; once it reports 0 left on the old key, the
old key can be removed from ``VAULT_PREVIOUS_MASTER_KEYS``.
"""

from django.core.management.base import BaseCommand

from apps.candidates import vault
from apps.candidates.models import Candidate, CandidateKey


class Command(BaseCommand):
    help = "Re-wrap every data key with the current master key."

    def handle(self, *args, **options):
        ids = CandidateKey.objects.filter(shredded_at__isnull=True).values_list("candidate_id", flat=True)
        done = sum(vault.rewrap(candidate) for candidate in Candidate.objects.filter(pk__in=list(ids)))
        current = vault._current_master()[0]
        left = CandidateKey.objects.filter(shredded_at__isnull=True).exclude(master_key_id=current).count()
        self.stdout.write(self.style.SUCCESS(f"Re-wrapped {done} keys; {left} left on an older key."))
