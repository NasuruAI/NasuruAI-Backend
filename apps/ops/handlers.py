"""Task kinds for operations."""

from datetime import date

from apps.taskq.registry import task

from . import services


@task("ops.ats_regression", queue="ingest", max_attempts=2, lease_seconds=900, priority=8)
def ats_regression(ctx):
    """Re-read saved forms per ATS; alert (once per ATS per day) below 90%.
    Re-running the same day updates that day's row, never a second alert."""
    return {"runs": services.run_regression(date.fromisoformat(ctx.payload["run_on"]))}
