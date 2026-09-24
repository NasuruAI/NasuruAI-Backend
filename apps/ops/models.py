"""Operations for Nasuru AI staff (build plan B20).

* :class:`AtsRegressionRun` — the nightly check that each ATS reader still
  reads the forms it read before (M3-10, US-603). One row per ATS per day, so
  the alert below 90% goes out once per ATS per day.
"""

from django.db import models

from apps.core.models import BaseModel


class AtsRegressionRun(BaseModel):
    ats = models.CharField(max_length=24)
    run_on = models.DateField()
    checked = models.PositiveIntegerField(default=0)
    passed = models.PositiveIntegerField(default=0)
    rate = models.DecimalField(max_digits=5, decimal_places=4, null=True, blank=True)
    failing = models.JSONField(default=list, blank=True, help_text="[{job_id, reason, missing_keys}]")
    alerted = models.BooleanField(default=False)

    class Meta:
        ordering = ("-run_on", "ats")
        constraints = [
            models.UniqueConstraint(fields=["ats", "run_on"], name="one_regression_run_per_ats_day")
        ]

    def __str__(self) -> str:
        return f"{self.ats} {self.run_on}: {self.rate}"
