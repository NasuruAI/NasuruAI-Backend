"""Prove the whole pipeline works: ledger, broker, worker, and back.

Exits non-zero if no worker answers in time, so it can gate a deploy.
"""

import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.taskq import api
from apps.taskq.models import TaskRun


class Command(BaseCommand):
    help = "Enqueue a taskq.ping and wait for a worker to run it."

    def add_arguments(self, parser):
        parser.add_argument("--timeout", type=float, default=30.0)

    def handle(self, *args, timeout=30.0, **options):
        with transaction.atomic():
            enqueued = api.enqueue("taskq.ping")
        started = time.monotonic()
        while time.monotonic() - started < timeout:
            task = TaskRun.objects.get(pk=enqueued.id)
            if task.state == TaskRun.State.SUCCEEDED:
                elapsed = time.monotonic() - started
                self.stdout.write(self.style.SUCCESS(f"pong in {elapsed:.2f}s from {task.result}"))
                return
            if task.is_finished:
                raise CommandError(f"Ping ended as {task.state}: {task.error}")
            time.sleep(0.2)
        raise CommandError(
            f"No worker answered within {timeout:.0f}s (task {enqueued.id} is {task.state}). "
            "Is `make worker` running and consuming the interactive queue?"
        )
