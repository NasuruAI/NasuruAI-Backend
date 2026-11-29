"""Re-run document extraction for documents that never finished reading.

Documents uploaded while the model was misconfigured (e.g. a blank gateway key,
or the old path that sent the whole file and was rejected) are left in
``extracting`` (stuck) or ``failed``. Once the pipeline is fixed, this re-queues
them so their facts are produced without the candidate re-uploading.

    python manage.py requeue_extractions --status extracting failed
    python manage.py requeue_extractions --dry-run
"""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.candidates.models import CandidateDocument
from apps.candidates.services import EXTRACTABLE
from apps.taskq import api as taskq


class Command(BaseCommand):
    help = "Re-queue extraction for candidate documents stuck in extracting/failed."

    def add_arguments(self, parser):
        parser.add_argument(
            "--status",
            nargs="+",
            default=["extracting", "failed"],
            help="Document statuses to re-queue (default: extracting failed).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List what would be re-queued without enqueuing anything.",
        )

    def handle(self, *args, **options):
        statuses = options["status"]
        dry_run = options["dry_run"]

        documents = CandidateDocument.objects.filter(status__in=statuses, kind__in=EXTRACTABLE).order_by(
            "created_at"
        )

        total = documents.count()
        self.stdout.write(f"Found {total} document(s) in {statuses} with an extractable kind.")

        requeued = 0
        for document in documents:
            label = f"{document.pk} {document.get_kind_display()} {document.original_filename!r}"
            if dry_run:
                self.stdout.write(f"  would re-queue: {label}")
                continue

            with transaction.atomic():
                enqueued = taskq.enqueue(
                    "candidates.extract_document",
                    {"document_id": str(document.pk)},
                    singleflight_key=f"candidates.extract:{document.pk}",
                    subject=f"candidate:{document.candidate_id}",
                )
                CandidateDocument.objects.filter(pk=document.pk).update(
                    status=CandidateDocument.Status.EXTRACTING,
                    extraction_error="",
                    extraction_task_id=enqueued.id,
                )
            requeued += 1
            self.stdout.write(f"  re-queued: {label}")

        if dry_run:
            self.stdout.write(self.style.WARNING(f"Dry run: {total} document(s) would be re-queued."))
        else:
            self.stdout.write(self.style.SUCCESS(f"Re-queued {requeued} document(s)."))
