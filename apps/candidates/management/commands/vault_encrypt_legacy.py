"""Encrypt candidate files stored before the vault existed.

    python manage.py vault_encrypt_legacy [--dry-run]

Idempotent: files already in the vault format are skipped, so it can be
re-run after an interruption. Each file is rewritten under a new key name and
the old object deleted only after the new one is saved.
"""

from django.core.management.base import BaseCommand

from apps.candidates import vault
from apps.candidates.models import CandidateDocument


class Command(BaseCommand):
    help = "Encrypt candidate documents stored before the vault (skips those already encrypted)."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        done = skipped = 0
        for document in CandidateDocument.objects.select_related("candidate").iterator():
            if not document.file or vault.is_encrypted(document.file):
                skipped += 1
                continue
            if options["dry_run"]:
                done += 1
                continue
            with document.file.open("rb") as handle:
                plain = handle.read()
            old_name = document.file.name
            vault.save(document.file, document.original_filename, document.candidate, plain)
            document.save(update_fields=["file", "updated_at"])
            if old_name:
                document.file.storage.delete(old_name)
            done += 1
        verb = "would encrypt" if options["dry_run"] else "encrypted"
        self.stdout.write(
            self.style.SUCCESS(f"{verb} {done} documents; {skipped} already encrypted or empty.")
        )
