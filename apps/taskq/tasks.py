"""Celery shims. The broker delivers task ids; the ledger does the rest."""

from celery import shared_task

from . import dispatch


@shared_task(name="taskq.run", acks_late=True, ignore_result=True)
def run_task(task_id: str) -> str:
    from .worker import default_worker_name, execute

    hostname = getattr(run_task.request, "hostname", None) or default_worker_name()
    return execute(task_id, worker=hostname)


@shared_task(name="taskq.relay_tick", ignore_result=True)
def relay_tick_task() -> dict:
    """Beat fallback for the relay. The ``taskq_relay`` command is the primary."""
    return dispatch.relay_tick()


@shared_task(name="taskq.prune", ignore_result=True)
def prune_task() -> dict:
    return dispatch.prune()
