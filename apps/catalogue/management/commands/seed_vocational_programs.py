"""Seed German vocational-training (Ausbildung) opportunities, UNVERIFIED.

The Ausbildung route is paid, employer-based training that leads to a recognised
qualification — and for Nigerians the standout is **nursing** (Pflegefachkraft),
which pays the most and is in acute shortage. We seed a curated set: nursing
(the recommended pick) plus a few other in-demand occupations, each with its
German-level gate (nursing needs B2; the rest B1, B2 recommended), a next intake
and its typical monthly training pay.

They go into the agency's programmes table (one umbrella "provider" school),
the same table study search reads for every other programme.

Figures (pay, levels) come from a December 2026 reading of Make it in Germany and
are **seeded stale** (verified in 2000): they show but carry an "awaiting
re-check" provenance until a researcher verifies them. Idempotent: keyed on the
programme name within the umbrella provider; a row a researcher has edited keeps
its values.

    uv run python manage.py seed_vocational_programs
"""

from datetime import UTC, date, datetime

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.catalogue.models import Intake, Requirement
from apps.schools.models import Country, Programme, School
from apps.sources.models import Source

UNVERIFIED = datetime(2000, 1, 1, tzinfo=UTC)
SOURCE_URL = "https://www.make-it-in-germany.com/en/visa-residence/types/vocational-training"
PROVIDER_SLUG = "german-ausbildung-providers-various"  # slugify of its name
RK = Requirement.Kind

# (name, subject, german_level, pay, months, recommended, intake_start, intake_deadline)
PROGRAMS = [
    (
        "Nursing (Pflegefachfrau/-mann)",
        "Nursing and care",
        "B2",
        "€1,340–1,500/month",
        36,
        True,
        date(2027, 10, 1),
        date(2027, 5, 1),
    ),
    (
        "Hotel and hospitality (Hotelfachfrau/-mann)",
        "Hospitality",
        "B1",
        "€1,000–1,200/month",
        36,
        False,
        date(2027, 9, 1),
        date(2027, 4, 1),
    ),
    (
        "Mechatronics technician (Mechatroniker)",
        "Mechatronics / engineering",
        "B1",
        "€1,050–1,250/month",
        42,
        False,
        date(2027, 9, 1),
        date(2027, 4, 1),
    ),
    (
        "IT specialist (Fachinformatiker)",
        "Information technology",
        "B2",
        "€1,050–1,200/month",
        36,
        False,
        date(2027, 9, 1),
        date(2027, 4, 1),
    ),
    (
        "Electronics technician (Elektroniker)",
        "Electrical engineering",
        "B1",
        "€1,000–1,200/month",
        42,
        False,
        date(2027, 9, 1),
        date(2027, 4, 1),
    ),
    (
        "Professional driver (Berufskraftfahrer)",
        "Logistics and transport",
        "B1",
        "€1,000–1,150/month",
        36,
        False,
        date(2027, 9, 1),
        date(2027, 4, 1),
    ),
]


class Command(BaseCommand):
    help = "Seed German Ausbildung opportunities (unverified: stale until a researcher verifies them)."

    @transaction.atomic
    def handle(self, *args, **options):
        source, _ = Source.objects.get_or_create(
            url=SOURCE_URL,
            defaults={
                "name": "Vocational training / Ausbildung (Make it in Germany)",
                "publisher": "Federal Government of Germany",
                "country": "DE",
                "kind": Source.Kind.OFFICIAL_PAGE,
            },
        )
        germany = Country.objects.filter(iso_code="DE").first() or Country.objects.create(
            iso_code="DE", name="Germany"
        )
        provider, _ = School.objects.get_or_create(
            slug=PROVIDER_SLUG,
            defaults={
                "name": "German Ausbildung providers (various)",
                "kind": School.Kind.TRAINING,
                "country": germany,
                "website": "https://www.make-it-in-germany.com/en/looking-for-foreign-professionals/training",
            },
        )

        created = 0
        for name, subject, level, pay, months, recommended, starts_on, deadline in PROGRAMS:
            programme, made = Programme.objects.get_or_create(
                school=provider,
                name=name,
                defaults={
                    "level": Programme.Level.VOCATIONAL,
                    "study_level": Programme.StudyLevel.VOCATIONAL,
                    "subject": subject,
                    "language_of_instruction": "German",
                    "duration_months": months,
                    "tuition_amount": 0,
                    "tuition_currency": "EUR",
                    "shortage_subject": True,
                    "recommended": recommended,
                    "training_pay": pay,
                    "url": SOURCE_URL,
                    "source": source,
                    "verified_at": UNVERIFIED,
                    "recheck_after": UNVERIFIED,
                },
            )
            created += made
            Requirement.objects.get_or_create(
                programme=programme,
                kind=RK.GERMAN_LEVEL,
                defaults={
                    "value": level,
                    "text": f"German at CEFR {level}"
                    + (" (B2 recommended)." if level == "B1" else " (Goethe or telc)."),
                },
            )
            Intake.objects.get_or_create(
                programme=programme,
                starts_on=starts_on,
                defaults={"deadline": deadline, "deadline_note": "Apply early; places fill up."},
            )

        self.stdout.write(
            self.style.SUCCESS(
                f"Vocational programmes: {created} created, {len(PROGRAMS) - created} already present — "
                "UNVERIFIED until a researcher confirms the pay and levels."
            )
        )
