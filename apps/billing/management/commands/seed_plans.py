"""Create the Nasuru AI plans with their allowances — but no prices.

Prices are a business decision kept out of this public repository. A plan
without a price can't be bought, so after seeding, staff set each price at
/api/ai/v1/staff/plans/ (or in admin). Idempotent: existing prices are never
touched.
"""

from django.core.management.base import BaseCommand

from apps.billing.models import Plan

PLANS = [
    # code, name, period, days, auto_renew, limits, features, order
    ("free", "Free", Plan.Period.FREE, 30, False, {"answer_pack": 3, "cv": 0, "coaching_session": 0}, [], 10),
    (
        "plus",
        "Plus",
        Plan.Period.MONTH,
        30,
        True,
        {"answer_pack": None, "cv": 5, "coaching_session": 0},
        [],
        20,
    ),
    (
        "pro",
        "Pro",
        Plan.Period.MONTH,
        30,
        True,
        {"answer_pack": None, "cv": None, "coaching_session": 10},
        ["extension", "email_tracking", "priority_alerts"],
        30,
    ),
    (
        "sprint",
        "Sprint pass (3 months of Pro)",
        Plan.Period.PASS,
        90,
        False,
        {"answer_pack": None, "cv": None, "coaching_session": 10},
        ["extension", "email_tracking", "priority_alerts"],
        40,
    ),
]


class Command(BaseCommand):
    help = "Create or update the plans and their allowances (prices are set by staff)."

    def handle(self, *args, **options):
        for code, name, period, days, renew, limits, features, order in PLANS:
            Plan.objects.update_or_create(
                code=code,
                defaults={
                    "name": name,
                    "period": period,
                    "duration_days": days,
                    "auto_renew": renew,
                    "limits": limits,
                    "features": features,
                    "display_order": order,
                },
            )
        unpriced = Plan.objects.exclude(period=Plan.Period.FREE).filter(price_amount__isnull=True).count()
        self.stdout.write(self.style.SUCCESS(f"{len(PLANS)} plans ready."))
        if unpriced:
            self.stdout.write(
                self.style.WARNING(f"{unpriced} paid plans have no price yet and can't be bought.")
            )
