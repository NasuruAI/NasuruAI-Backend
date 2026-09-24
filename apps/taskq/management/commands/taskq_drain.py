"""Run every ready task in this process. For local development without a worker."""

from django.core.management.base import BaseCommand

from apps.taskq import api


class Command(BaseCommand):
    help = "Run all ready tasks in-process (development only)."

    def add_arguments(self, parser):
        parser.add_argument("--max", type=int, default=1000)

    def handle(self, *args, max=1000, **options):
        ran = api.drain(max_tasks=max)
        self.stdout.write(f"Ran {ran} task(s).")
