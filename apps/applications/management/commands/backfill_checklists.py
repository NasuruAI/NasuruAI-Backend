"""Generate checklists for applications that never got one.

Applications created before a requirement set existed for their school (notably
catalogue schools created before ``seed_default_requirements`` ran) are stuck
with no checklist. This backfills them from the resolved requirement set — the
school's own if it has one, otherwise the seeded default.

Run by hand on the server after ``seed_default_requirements`` (deploy only runs
``migrate``):

    python manage.py backfill_checklists          # generate the missing ones
    python manage.py backfill_checklists --dry-run # just report what is missing
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from apps.applications.models import Application
from apps.applications.services import ensure_checklist


class Command(BaseCommand):
    help = "Generate checklists for applications that have none."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Report how many applications are missing a checklist without generating any.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        missing = Application.objects.filter(checklist__isnull=True, archived_at__isnull=True).select_related(
            "school", "programme"
        )
        total = missing.count()

        if dry_run:
            self.stdout.write(f"{total} application(s) have no checklist.")
            return

        generated = 0
        skipped = 0
        for application in missing.iterator():
            if ensure_checklist(application) is not None:
                generated += 1
            else:
                # No requirement set resolves (not even the default) — nothing to
                # snapshot. Seed the default first.
                skipped += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Backfilled {generated} checklist(s); "
                f"{skipped} left without one (no requirement set resolved)."
            )
        )
        if skipped:
            self.stdout.write(
                self.style.WARNING(
                    "Run `python manage.py seed_default_requirements` so the remaining "
                    "applications have a fallback set to snapshot."
                )
            )
