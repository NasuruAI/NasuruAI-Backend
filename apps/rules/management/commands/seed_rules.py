"""Seed a starter ruleset: the UK and German routes the Phase 0 exit test needs,
plus the US nationality gate that makes the nationality check necessary.

**Everything seeded here is unverified on purpose.** The figures come from the
build plan (checked September 2026 against secondary sources), not from a
researcher reading the official page. So each rule is seeded with a
verification date in the distant past: it is stale from the start, cannot
produce "Eligible" (PRD M1-12), and shows "awaiting re-verification" until a
researcher verifies the source (``/api/ai/v1/staff/sources/<id>/verify/``) or
publishes a checked version through the four-eyes workflow.

Idempotent: re-running updates the seeded rows by (route, key).
"""

from datetime import UTC, date, datetime
from typing import Any

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import transaction

from apps.rules.models import NationalityGate, Route, RulesetVersion, RuleVersion
from apps.sources.models import Source

User = get_user_model()
UNVERIFIED = datetime(2000, 1, 1, tzinfo=UTC)
SEED_USER = "rules-seed@nasuru.local"

OFFER_FROM_SPONSOR = {"==": [{"var": "offer.sponsor_licensed"}, True]}
OFFER_EXISTS = {"==": [{"var": "offer.exists"}, True]}
SALARY_AT_LEAST_VALUE = {">=": [{"var": "offer.salary"}, {"var": "$value"}]}

ROUTES: list[dict[str, Any]] = [
    {
        "code": "gb-skilled-worker",
        "country": "GB",
        "name": "Skilled Worker visa",
        "family": "work",
        "leads_to_pr": True,
        "months": 6,
        "source": "https://www.gov.uk/skilled-worker-visa",
        "order": 10,
        "rules": [
            (
                "job_offer",
                "",
                "A job offer from a UK employer with a sponsor licence",
                OFFER_FROM_SPONSOR,
                None,
                "",
                "A job offer from a UK employer with a sponsor licence.",
                True,
            ),
            (
                "salary_general",
                "salary",
                "Salary at or above the general threshold",
                SALARY_AT_LEAST_VALUE,
                41700,
                "GBP",
                "A salary of at least £{value} a year (general threshold).",
                True,
            ),
            (
                "salary_new_entrant",
                "salary",
                "Under 26: salary at or above the new-entrant rate",
                {"and": [{"<": [{"var": "age"}, 26]}, SALARY_AT_LEAST_VALUE]},
                33400,
                "GBP",
                "If you're under 26, a salary of at least £{value} a year (new-entrant rate).",
                True,
            ),
            (
                "english_b2",
                "",
                "English at CEFR B2 or above (since 8 Jan 2026)",
                {">=": [{"var": "english.cefr_rank"}, 4]},
                None,
                "",
                "Proof of English at CEFR level B2, for example an approved English test.",
                True,
            ),
        ],
    },
    {
        "code": "gb-graduate",
        "country": "GB",
        "name": "Graduate visa",
        "family": "post_study",
        "leads_to_pr": False,
        "months": 0,
        "source": "https://www.gov.uk/graduate-visa",
        "order": 30,
        "rules": [
            (
                "uk_degree",
                "",
                "A degree completed in the UK on a Student visa",
                {"==": [{"var": "education.uk_degree_on_student_visa"}, True]},
                None,
                "",
                "A UK degree completed on a Student visa (study in the UK first).",
                True,
            ),
        ],
    },
    {
        "code": "gb-student",
        "country": "GB",
        "name": "Student visa",
        "family": "study",
        "leads_to_pr": False,
        "months": 9,
        "source": "https://www.gov.uk/student-visa",
        "order": 20,
        "rules": [
            (
                "offer_of_place",
                "",
                "An unconditional offer (CAS) from a licensed student sponsor",
                {"==": [{"var": "study_offer.cas"}, True]},
                None,
                "",
                "An unconditional offer from a licensed UK student sponsor (a CAS).",
                True,
            ),
        ],
    },
    {
        "code": "de-blue-card",
        "country": "DE",
        "name": "EU Blue Card",
        "family": "work",
        "leads_to_pr": True,
        "months": 5,
        "source": "https://www.make-it-in-germany.com/en/visa-residence/types/eu-blue-card",
        "order": 10,
        "rules": [
            (
                "degree",
                "",
                "A university degree",
                {"==": [{"var": "education.has_degree"}, True]},
                None,
                "",
                "A university degree (bachelor's or higher) recognised in Germany.",
                True,
            ),
            (
                "job_offer",
                "",
                "A job offer in Germany",
                OFFER_EXISTS,
                None,
                "",
                "A job offer from an employer in Germany.",
                True,
            ),
            (
                "salary_general",
                "salary",
                "Salary at or above the general Blue Card threshold",
                SALARY_AT_LEAST_VALUE,
                50700,
                "EUR",
                "A salary of at least €{value} a year.",
                True,
            ),
            (
                "salary_shortage",
                "salary",
                "Shortage occupation: salary at or above the lower threshold",
                {"and": [{"==": [{"var": "offer.shortage_occupation"}, True]}, SALARY_AT_LEAST_VALUE]},
                45934,
                "EUR",
                "In a shortage occupation such as IT or engineering, a salary of at least €{value} a year.",
                True,
            ),
        ],
    },
    {
        "code": "de-opportunity-card",
        "country": "DE",
        "name": "Opportunity Card (Chancenkarte)",
        "family": "job_seeker",
        "leads_to_pr": False,
        "months": 4,
        "source": "https://www.make-it-in-germany.com/en/visa-residence/types/job-search-opportunity-card",
        "order": 20,
        "rules": [
            (
                "qualification",
                "",
                "A degree or a vocational qualification of at least two years",
                {">=": [{"var": "education.highest_rank"}, 2]},
                None,
                "",
                "A university degree or a vocational qualification of at least two years.",
                True,
            ),
            (
                "language",
                "",
                "Basic German (A1) or English at B2",
                {"or": [{">=": [{"var": "german.cefr_rank"}, 1]}, {">=": [{"var": "english.cefr_rank"}, 4]}]},
                None,
                "",
                "German at A1 or English at B2.",
                True,
            ),
        ],
    },
    {
        "code": "de-ausbildung",
        "country": "DE",
        "name": "Vocational training (Ausbildung)",
        "family": "vocational",
        # Paid, employer-based training that leads to a recognised qualification
        # and, after a few years of work, to settlement — so it is a PR path.
        "leads_to_pr": True,
        "months": 6,
        "source": "https://www.make-it-in-germany.com/en/visa-residence/types/vocational-training",
        "order": 25,
        "rules": [
            (
                "german_b2",
                "",
                "German at CEFR B2",
                {">=": [{"var": "german.cefr_rank"}, 4]},
                None,
                "",
                (
                    "German at CEFR B2 — the level nursing and most Ausbildung schools require "
                    "(a Goethe or telc certificate proves it)."
                ),
                True,
            ),
            (
                "training_place",
                "",
                "A training contract (Ausbildungsvertrag)",
                OFFER_EXISTS,
                None,
                "",
                (
                    "A training contract (Ausbildungsvertrag) with a German employer — this is what "
                    "the visa is issued for. Our recommended programmes show who is hiring."
                ),
                True,
            ),
            (
                "school_qualification",
                "",
                "A completed secondary-school qualification",
                {">=": [{"var": "education.highest_rank"}, 1]},
                None,
                "",
                "A completed secondary-school qualification (SSCE/WAEC or above).",
                True,
            ),
        ],
    },
    {
        "code": "us-f1",
        "country": "US",
        "name": "F-1 student visa",
        "family": "study",
        "leads_to_pr": False,
        "months": 8,
        "source": "https://travel.state.gov/content/travel/en/us-visas.html",
        "order": 20,
        "rules": [
            (
                "i20",
                "",
                "An I-20 from a SEVP-certified school",
                {"==": [{"var": "study_offer.i20"}, True]},
                None,
                "",
                "An I-20 from a SEVP-certified US school.",
                True,
            ),
        ],
        "gates": [
            (
                "NG",
                "blocked",
                (
                    "Since 1 January 2026, F, M and J visas and immigrant visas are suspended for "
                    "Nigerian nationals under a partial travel ban. Check the listed exceptions before applying."
                ),
                date(2026, 1, 1),
            ),
        ],
    },
    {
        "code": "us-h1b",
        "country": "US",
        "name": "H-1B specialty occupation",
        "family": "work",
        "leads_to_pr": True,
        "months": 12,
        "source": "https://www.uscis.gov/working-in-the-united-states/h-1b-specialty-occupations",
        "order": 10,
        "rules": [
            (
                "degree",
                "",
                "A bachelor's degree or higher",
                {"==": [{"var": "education.has_degree"}, True]},
                None,
                "",
                "A bachelor's degree or higher, or its equivalent.",
                True,
            ),
            (
                "employer_petition",
                "",
                "A US employer willing to petition and pay the fee",
                OFFER_EXISTS,
                None,
                "",
                "A US employer willing to file your H-1B petition (new petitions carry a $100,000 fee).",
                True,
            ),
        ],
    },
]


class Command(BaseCommand):
    help = "Seed the starter ruleset (unverified: stale until a researcher verifies it)."

    def handle(self, *args, **options):
        call_command("seed_sources", verbosity=0)
        seeder, _ = User.objects.get_or_create(email=SEED_USER, defaults={"is_active": False})
        rules_count = gates_count = 0
        with transaction.atomic():
            for spec in ROUTES:
                source = Source.objects.get(url=spec["source"])
                route, _ = Route.objects.update_or_create(
                    code=spec["code"],
                    defaults={
                        "country": spec["country"],
                        "name": spec["name"],
                        "family": spec["family"],
                        "leads_to_pr": spec["leads_to_pr"],
                        "typical_months_to_arrival": spec["months"],
                        "guide_source": source,
                        "display_order": spec["order"],
                    },
                )
                for key, group, description, logic, value, unit, gap_text, closable in spec["rules"]:
                    RuleVersion.objects.update_or_create(
                        route=route,
                        key=key,
                        status=RuleVersion.Status.PUBLISHED,
                        defaults={
                            "group": group,
                            "description": description,
                            "logic": logic,
                            "value": value,
                            "unit": unit,
                            "gap_text": gap_text,
                            "closable": closable,
                            "effective_from": date(2025, 1, 1),
                            "source": source,
                            "verified_at": UNVERIFIED,
                            "recheck_after": UNVERIFIED,
                            "drafted_by": seeder,
                            "approved_by": seeder,
                        },
                    )
                    rules_count += 1
                for nationality, effect, note, since in spec.get("gates", []):
                    NationalityGate.objects.update_or_create(
                        route=route,
                        nationality=nationality,
                        defaults={
                            "effect": effect,
                            "note": note,
                            "effective_from": since,
                            "source": source,
                            "verified_at": UNVERIFIED,
                            "recheck_after": UNVERIFIED,
                        },
                    )
                    gates_count += 1
            links = {
                "gb-student": ["gb-graduate"],
                "gb-graduate": ["gb-skilled-worker"],
                "de-opportunity-card": ["de-blue-card"],
                # After qualifying, an Ausbildung graduate can move into skilled work.
                "de-ausbildung": ["de-blue-card"],
            }
            for code, targets in links.items():
                Route.objects.get(code=code).leads_to.set(Route.objects.filter(code__in=targets))
            row, _ = RulesetVersion.objects.get_or_create(id=1)
            row.version += 1
            row.save()
        self.stdout.write(
            self.style.WARNING(
                f"Seeded {len(ROUTES)} routes, {rules_count} rules, {gates_count} nationality gates — all UNVERIFIED "
                "(stale) until a researcher checks them against their sources."
            )
        )
