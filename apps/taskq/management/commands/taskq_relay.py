"""The outbox relay: one leader publishes due tasks and recovers lost ones.

Run one per environment (``make relay``). Start a second as a standby: it waits
for the leader's session advisory lock and takes over if the leader dies.
Leadership is an optimisation, not a safety property — two relays running at
once split the work through ``SKIP LOCKED`` rather than double-sending it.
"""

import time

from django.core.management.base import BaseCommand
from django.db import connection

from apps.taskq import dispatch


class Command(BaseCommand):
    help = "Publish due tasks, re-publish lost ones and recover expired leases."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="One pass, then exit.")
        parser.add_argument("--interval", type=float, default=1.0, help="Seconds between passes.")

    def _try_lead(self) -> bool:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [dispatch.RELAY_LOCK_KEY])
            return bool(cursor.fetchone()[0])

    def handle(self, *args, once=False, interval=1.0, **options):
        while not self._try_lead():
            if once:
                self.stdout.write("Another relay is leading; standing by.")
                return
            time.sleep(5)
        self.stdout.write(self.style.SUCCESS("Relay leading."))
        try:
            while True:
                swept = dispatch.sweep_expired_leases()
                sent = dispatch.relay_once()
                if once:
                    self.stdout.write(f"swept={swept} sent={sent}")
                    return
                time.sleep(interval)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_unlock(%s)", [dispatch.RELAY_LOCK_KEY])
