"""Create the Nasuru AI plans with their allowances and sample prices.

Each paid tier gets a sample weekly price and discounts so it's buyable out
of the box; admins tune them at /api/ai/v1/staff/plans/ (or in admin). A
sample price is only written when a plan has none yet, so re-running never
overwrites a price an admin has set.
"""

from decimal import Decimal
from typing import Any

from django.core.management.base import BaseCommand

from apps.billing.models import Plan

# Structural plan rows plus a SAMPLE weekly price and discounts. The weekly
# price is the base; monthly and yearly are derived from it with the discounts
# (Plan). Sample prices are only applied to a plan that has none yet, so an
# admin's own prices are never overwritten on a re-run.
PLANS: list[dict[str, Any]] = [
    {
        "code": "free",
        "name": "Free",
        "period": Plan.Period.FREE,
        "limits": {"answer_pack": 3, "cv": 0, "coaching_session": 0},
        "features": [],
        "order": 10,
    },
    {
        "code": "plus",
        "name": "Plus",
        "period": Plan.Period.MONTH,
        "limits": {"answer_pack": None, "cv": 5, "coaching_session": 0},
        "features": [],
        "order": 20,
        "weekly_price": Decimal("2500"),
        "monthly_discount_percent": Decimal("10"),
        "yearly_discount_percent": Decimal("20"),
    },
    {
        "code": "pro",
        "name": "Pro",
        "period": Plan.Period.MONTH,
        "limits": {"answer_pack": None, "cv": None, "coaching_session": 10},
        "features": ["extension", "email_tracking", "priority_alerts"],
        "order": 30,
        "weekly_price": Decimal("4000"),
        "monthly_discount_percent": Decimal("12"),
        "yearly_discount_percent": Decimal("25"),
    },
]


class Command(BaseCommand):
    help = "Create or update plans and their allowances, with sample weekly prices and discounts."

    def handle(self, *args, **options):
        for spec in PLANS:
            plan, _ = Plan.objects.update_or_create(
                code=spec["code"],
                defaults={
                    "name": spec["name"],
                    "period": spec["period"],
                    "limits": spec["limits"],
                    "features": spec["features"],
                    "display_order": spec["order"],
                },
            )
            # Seed sample pricing only where none is set, so admin edits stick.
            if spec.get("weekly_price") is not None and plan.weekly_price is None:
                plan.weekly_price = spec["weekly_price"]
                plan.monthly_discount_percent = spec["monthly_discount_percent"]
                plan.yearly_discount_percent = spec["yearly_discount_percent"]
                plan.save(
                    update_fields=[
                        "weekly_price",
                        "monthly_discount_percent",
                        "yearly_discount_percent",
                        "updated_at",
                    ]
                )
        self.stdout.write(self.style.SUCCESS(f"{len(PLANS)} plans ready."))
        for plan in Plan.objects.filter(code__in=[s["code"] for s in PLANS if "weekly_price" in s]):
            self.stdout.write(
                f"  {plan.code}: week {plan.weekly_price}, month {plan.monthly_price}, year {plan.yearly_price}"
            )
